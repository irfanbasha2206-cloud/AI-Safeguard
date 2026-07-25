import os
import re
import sqlite3
import requests
import pandas as pd
from datetime import datetime, timedelta
from time import mktime
from zoneinfo import ZoneInfo
from functools import wraps
import json
import folium
import feedparser
from flask import Flask, render_template, request, redirect, session, url_for, flash, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from flask_mail import Mail, Message
from flask_caching import Cache
from dotenv import load_dotenv

load_dotenv()

IST = ZoneInfo("Asia/Kolkata")  # All timestamps for danger-zone detection use India Standard Time

app = Flask(__name__)
app.secret_key = os.getenv('SECRET_KEY', 'safety_alert_secret_change_in_production')
app.config['MAIL_SERVER'] = 'smtp.gmail.com'
app.config['MAIL_PORT'] = 587
app.config['MAIL_USE_TLS'] = True
app.config['MAIL_USERNAME'] = os.getenv('MAIL_USERNAME', 'your_email@gmail.com')
app.config['MAIL_PASSWORD'] = os.getenv('MAIL_PASSWORD', 'your_app_password')
mail = Mail(app)

# Configure cache for NCRB data (daily refresh)
cache = Cache(app, config={'CACHE_TYPE': 'simple', 'CACHE_DEFAULT_TIMEOUT': 86400})  # 24 hours

DATABASE = "safety.db"
KNOWIVATE_NEWS_URL = "https://news.knowivate.com/api/v1/news?category=crime&country=in"
NCRB_CSV_URL = "https://raw.githubusercontent.com/your-repo/ncrb-crime-data/main/crime_data.csv"  # Replace with actual URL
NCRB_LOCAL_PATH = "data/ncrb_crime_data.csv"

# -----------------------------
# Database Initialization
# -----------------------------
def init_db():
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            is_admin INTEGER DEFAULT 0
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS crime_data(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            area TEXT,
            crime_type TEXT,
            latitude REAL,
            longitude REAL,
            risk_level TEXT,
            reported_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            source TEXT DEFAULT 'ncrb'
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS contacts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            name TEXT,
            email TEXT,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS incidents(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            area TEXT,
            crime_type TEXT,
            latitude REAL,
            longitude REAL,
            description TEXT,
            date_created TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_locations(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            latitude REAL,
            longitude REAL,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)
    conn.commit()
    conn.close()
    seed_sample_data()

def seed_sample_data():
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    
    # Insert admin user if not exists
    cur.execute("SELECT * FROM users WHERE email='admin@safeguard.com'")
    if not cur.fetchone():
        admin_pw = generate_password_hash("admin123")
        cur.execute("INSERT INTO users (username, email, password, is_admin) VALUES (?,?,?,?)",
                    ("Administrator", "admin@safeguard.com", admin_pw, 1))
    
    # Insert sample crime data if empty
    cur.execute("SELECT COUNT(*) FROM crime_data")
    if cur.fetchone()[0] == 0:
        sample_crimes = [
            ("T Nagar", "Women Harassment", 13.0418, 80.2337, "HIGH", "ncrb"),
            ("Anna Nagar", "Chain Snatching", 13.0843, 80.2705, "MEDIUM", "ncrb"),
            ("Velachery", "Robbery", 12.9791, 80.2209, "LOW", "ncrb"),
            ("Kodambakkam", "Kidnapping", 13.0524, 80.2437, "HIGH", "ncrb"),
            ("Adyar", "Child Abuse", 13.0062, 80.2575, "MEDIUM", "ncrb")
        ]
        cur.executemany("INSERT INTO crime_data (area, crime_type, latitude, longitude, risk_level, source) VALUES (?,?,?,?,?,?)", sample_crimes)
    
    conn.commit()
    conn.close()

init_db()

# -----------------------------
# Helper Functions
# -----------------------------
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({"error": "Unauthorized"}), 401
        conn = sqlite3.connect(DATABASE)
        cur = conn.cursor()
        cur.execute("SELECT is_admin FROM users WHERE id=?", (session['user_id'],))
        admin = cur.fetchone()[0]
        conn.close()
        if not admin:
            return jsonify({"error": "Admin required"}), 403
        return f(*args, **kwargs)
    return decorated_function

def get_ncrb_crime_data():
    """Fetch NCRB crime data from CSV file"""
    try:
        # Try to load local CSV first
        if os.path.exists(NCRB_LOCAL_PATH):
            df = pd.read_csv(NCRB_LOCAL_PATH)
            return df.to_dict('records')
        else:
            # Fallback to sample data
            return [
                {"district": "Chennai", "crime_type": "Women Harassment", "incidents": 1250, "latitude": 13.0827, "longitude": 80.2707},
                {"district": "Coimbatore", "crime_type": "Robbery", "incidents": 890, "latitude": 11.0168, "longitude": 76.9558},
                {"district": "Madurai", "crime_type": "Kidnapping", "incidents": 450, "latitude": 9.9252, "longitude": 78.1198},
                {"district": "Tiruchirappalli", "crime_type": "Chain Snatching", "incidents": 320, "latitude": 10.7905, "longitude": 78.7047},
                {"district": "Salem", "crime_type": "Child Abuse", "incidents": 210, "latitude": 11.6643, "longitude": 78.1460}
            ]
    except Exception as e:
        print(f"Error loading NCRB data: {e}")
        return []

def get_knowivate_news():
    """Fetch crime news from Knowivate API"""
    try:
        response = requests.get(KNOWIVATE_NEWS_URL, timeout=10)
        if response.status_code == 200:
            data = response.json()
            return data.get('articles', [])[:5]
        else:
            return get_dummy_news()
    except Exception as e:
        print(f"Error fetching Knowivate news: {e}")
        return get_dummy_news()

def get_dummy_news():
    """Fallback dummy news when API fails"""
    return [
        {"title": "Chennai police launch night patrolling after chain snatching incidents", "description": "Increased police presence in high-risk areas to curb street crimes.", "url": "#", "source": "Times of India"},
        {"title": "Women safety app usage rises 40% in Tamil Nadu", "description": "More women using safety apps to share live location with family.", "url": "#", "source": "The Hindu"},
        {"title": "AI-powered surveillance cameras installed in Chennai high-risk zones", "description": "Real-time alert system to detect suspicious activities.", "url": "#", "source": "News18"},
        {"title": "Crime rate drops in Coimbatore after community policing", "description": "Residents report feeling safer after local meetings with police.", "url": "#", "source": "Deccan Chronicle"},
        {"title": "New helpline number launched for women safety in Tamil Nadu", "description": "24/7 emergency response system now active across the state.", "url": "#", "source": "Business Standard"}
    ]

# -----------------------------
# Live Danger-Zone Detection (free, keyless — Google News RSS)
# -----------------------------
# Known areas we can geocode instantly without hitting an external geocoder.
# Extend this as you add more cities/localities to your coverage.
AREA_COORDS = {
    "T Nagar": (13.0418, 80.2337), "Anna Nagar": (13.0843, 80.2705),
    "Velachery": (12.9791, 80.2209), "Kodambakkam": (13.0524, 80.2437),
    "Adyar": (13.0062, 80.2575), "Tambaram": (12.9249, 80.1000),
    "Guindy": (13.0067, 80.2206), "Porur": (13.0374, 80.1575),
    "Nungambakkam": (13.0604, 80.2427), "Perambur": (13.1197, 80.2436),
    "Ambattur": (13.1143, 80.1548), "Chromepet": (12.9516, 80.1462),
    "Vadapalani": (13.0503, 80.2124), "Mylapore": (13.0339, 80.2619),
    "Egmore": (13.0732, 80.2609), "Pallavaram": (12.9675, 80.1491),
    "Sholinganallur": (12.9010, 80.2279), "Thiruvanmiyur": (12.9830, 80.2594),
    "OMR": (12.8996, 80.2270), "ECR": (12.8406, 80.2336),
    "Chennai": (13.0827, 80.2707), "Coimbatore": (11.0168, 76.9558),
    "Madurai": (9.9252, 78.1198), "Tiruchirappalli": (10.7905, 78.7047),
    "Salem": (11.6643, 78.1460),
}

# Keyword -> severity weight (higher = more dangerous). Used to auto-assign risk level.
CRIME_KEYWORDS = {
    "murder": 4, "rape": 4, "kidnapping": 4, "kidnap": 4, "acid attack": 4,
    "human trafficking": 4, "sexual assault": 4,
    "molestation": 3, "dowry": 3, "gang rape": 4, "abduction": 3,
    "robbery": 2, "harassment": 2, "eve teasing": 2, "stalking": 2,
    "assault": 2, "domestic violence": 2, "extortion": 2,
    "chain snatching": 1, "theft": 1, "burglary": 1, "pickpocket": 1,
}

GOOGLE_NEWS_RSS = "https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en"


NEWS_CATEGORIES = {
    "Child Abuse": "child abuse OR child safety OR minor kidnapped Tamil Nadu when:7d",
    "Women Harassment": "women harassment OR eve teasing OR molestation Tamil Nadu when:7d",
    "Chain Snatching": "chain snatching Chennai OR Tamil Nadu when:7d",
    "Robbery": "robbery OR burglary Chennai OR Tamil Nadu when:7d",
    "Kidnapping": "kidnapping OR abduction Tamil Nadu when:7d",
}


NEWS_HEADERS = {
    # Google News blocks/empties requests without a browser-like User-Agent — this was why
    # every category silently returned 0 articles and the app fell back to dummy news.
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}
BING_NEWS_RSS = "https://www.bing.com/news/search?q={query}&format=RSS"


def _parse_feed_entries(url, category, cutoff, per_category, seen_urls):
    """Fetch + parse one RSS feed with a real User-Agent, return matching entries."""
    out = []
    try:
        resp = requests.get(url, headers=NEWS_HEADERS, timeout=10)
        feed = feedparser.parse(resp.content)
        print(f"[news] {category}: HTTP {resp.status_code}, {len(feed.entries)} raw entries from {url.split('/')[2]}")
        if feed.entries:
            first = feed.entries[0]
            print(f"[news]   sample: '{first.title[:60]}' published_raw='{getattr(first, 'published', 'N/A')}'")
    except Exception as e:
        print(f"[news] {category}: fetch failed ({e})")
        return out
    for entry in feed.entries:
        if len(out) >= per_category:
            break
        try:
            published = datetime.fromtimestamp(mktime(entry.published_parsed), tz=ZoneInfo("UTC")).astimezone(IST)
        except Exception:
            published = datetime.now(IST)
        if published < cutoff or entry.link in seen_urls:
            continue
        seen_urls.add(entry.link)
        desc = re.sub("<[^<]+?>", "", getattr(entry, "summary", ""))[:100].rstrip()
        out.append({
            "title": re.sub("<[^<]+?>", "", entry.title),
            "description": desc,
            "url": entry.link,          # clickable, opens the exact original source article
            "category": category,
            "published_ist": published.strftime("%d %b, %I:%M %p"),
        })
    return out


def fetch_categorized_crime_news(hours_back=24 * 30, per_category=3):
    """Runs one free RSS query per safety category (Google News primary, Bing News RSS
    fallback if Google returns nothing) so the feed stays focused on what matters for
    personal safety, with a category tag and a short (minimal) description per article."""
    cutoff = datetime.now(IST) - timedelta(hours=hours_back)
    results = []
    seen_urls = set()
    for category, query in NEWS_CATEGORIES.items():
        gnews_url = GOOGLE_NEWS_RSS.format(query=requests.utils.quote(query))
        entries = _parse_feed_entries(gnews_url, category, cutoff, per_category, seen_urls)
        if not entries:
            bing_url = BING_NEWS_RSS.format(query=requests.utils.quote(query))
            entries = _parse_feed_entries(bing_url, category, cutoff, per_category, seen_urls)
        results.extend(entries)
    results.sort(key=lambda a: a["published_ist"], reverse=True)
    print(f"[news] total live articles collected: {len(results)}")
    return results


def fetch_live_crime_news(query="crime OR robbery OR kidnapping OR harassment Chennai Tamil Nadu when:7d", hours_back=24 * 15):
    """Free, keyless RSS crime-news fetch (Google News RSS), filtered to the last `hours_back`
    hours and timestamped in IST. No API key, no rate limit, works in production."""
    url = GOOGLE_NEWS_RSS.format(query=requests.utils.quote(query))
    try:
        resp = requests.get(url, headers=NEWS_HEADERS, timeout=10)
        feed = feedparser.parse(resp.content)
        cutoff = datetime.now(IST) - timedelta(hours=hours_back)
        articles = []
        for entry in feed.entries:
            try:
                published = datetime.fromtimestamp(mktime(entry.published_parsed), tz=ZoneInfo("UTC")).astimezone(IST)
            except Exception:
                published = datetime.now(IST)
            if published < cutoff:
                continue
            source_title = entry.get("source", {}).get("title", "Google News") if isinstance(entry.get("source"), dict) else "Google News"
            articles.append({
                "title": entry.title,
                "description": re.sub("<[^<]+?>", "", getattr(entry, "summary", "")),
                "url": entry.link,
                "source": source_title,
                "published_ist": published.strftime("%Y-%m-%d %H:%M IST"),
            })
        return articles
    except Exception as e:
        print(f"Error fetching live crime news: {e}")
        return []


def extract_danger_zones_from_news(articles):
    """Scan article title+description for a known area name and a crime keyword.
    Any match gets inserted into crime_data as a live, news-sourced danger zone
    (deduped per area+crime_type+day so re-runs don't spam duplicates)."""
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    detected = []
    for article in articles:
        text = f"{article['title']} {article.get('description', '')}".lower()

        matched_area = next((area for area in AREA_COORDS if area.lower() in text), None)
        if not matched_area:
            continue

        matched_crime, weight = None, 0
        for kw, w in CRIME_KEYWORDS.items():
            if kw in text and w > weight:
                matched_crime, weight = kw.title(), w
        if not matched_crime:
            continue

        risk = "HIGH" if weight >= 3 else ("MEDIUM" if weight == 2 else "LOW")
        lat, lng = AREA_COORDS[matched_area]

        cur.execute("""SELECT id FROM crime_data WHERE area=? AND crime_type=? AND source='news_live'
                       AND date(reported_date)=date('now')""", (matched_area, matched_crime))
        if cur.fetchone():
            continue

        cur.execute("""INSERT INTO crime_data (area, crime_type, latitude, longitude, risk_level, source)
                       VALUES (?,?,?,?,?,?)""", (matched_area, matched_crime, lat, lng, risk, "news_live"))
        detected.append({
            "area": matched_area, "crime_type": matched_crime, "risk": risk,
            "url": article["url"], "published_ist": article["published_ist"],
        })
    conn.commit()
    conn.close()
    return detected


@cache.cached(timeout=21600, key_prefix='refresh_danger_zones')  # re-scan news at most every 6 hours
def refresh_danger_zones_cached():
    articles = fetch_live_crime_news()
    return extract_danger_zones_from_news(articles)


def predict_risk(area, crime_type=None):
    """Enhanced risk prediction using incident count + crime type weight."""
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM incidents WHERE area LIKE ?", (f'%{area}%',))
    incident_count = cur.fetchone()[0]
    
    # Weight by crime severity
    severity = {"Women Harassment": 2, "Child Abuse": 3, "Robbery": 2, "Chain Snatching": 1, "Kidnapping": 4}
    weight = severity.get(crime_type, 1) if crime_type else 1
    
    score = incident_count * weight
    if score >= 15:
        return "HIGH", min(score, 100)
    elif score >= 5:
        return "MEDIUM", score
    else:
        return "LOW", score

# -----------------------------
# Single Page Application - serve index.html for all routes
# -----------------------------
@app.route("/")
@app.route("/login")
@app.route("/register")
@app.route("/dashboard")
def index():
    return render_template("index.html")

# -----------------------------
# API Endpoints
# -----------------------------
@app.route("/api/check-session")
def check_session():
    if 'user_id' in session:
        return jsonify({"logged_in": True, "username": session['username'], "is_admin": session.get('is_admin', False)})
    return jsonify({"logged_in": False})

@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.json
    email = data.get("email")
    password = data.get("password")
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE email=?", (email,))
    user = cur.fetchone()
    conn.close()
    if user and check_password_hash(user[3], password):
        session["user_id"] = user[0]
        session["username"] = user[1]
        session["is_admin"] = user[4]
        return jsonify({"success": True, "is_admin": user[4], "username": user[1]})
    return jsonify({"success": False, "error": "Invalid credentials"}), 401

@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.json
    username = data.get("username")
    email = data.get("email")
    password = data.get("password")
    confirm = data.get("confirm")
    if password != confirm:
        return jsonify({"success": False, "error": "Passwords do not match"}), 400
    hashed = generate_password_hash(password)
    try:
        conn = sqlite3.connect(DATABASE)
        cur = conn.cursor()
        cur.execute("INSERT INTO users(username, email, password) VALUES(?,?,?)",
                    (username, email, hashed))
        conn.commit()
        conn.close()
        return jsonify({"success": True})
    except:
        return jsonify({"success": False, "error": "Email already exists"}), 400

@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"success": True})

@app.route("/api/news")
@cache.cached(timeout=1800, query_string=True)  # refresh every 30 min, avoid hammering RSS on every page load
def api_news():
    articles = fetch_categorized_crime_news()
    return jsonify(articles if articles else get_dummy_news())

@app.route("/api/danger-zones/refresh")
def api_refresh_danger_zones():
    """Scans free news RSS for fresh crime mentions and adds any new danger zones
    to the map. Safe to call often — internally cached/rate-limited to once per 6h."""
    detected = refresh_danger_zones_cached()
    return jsonify({
        "detected": detected,
        "count": len(detected),
        "checked_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
    })

@app.route("/api/ncrb-data")
def api_ncrb_data():
    data = get_ncrb_crime_data()
    return jsonify(data)

@app.route("/api/search-crime")
def search_crime():
    area = request.args.get('area', '')
    crime_type = request.args.get('type', '')
    
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    
    query = "SELECT area, crime_type, latitude, longitude, risk_level FROM crime_data WHERE 1=1"
    params = []
    
    if area:
        query += " AND area LIKE ?"
        params.append(f'%{area}%')
    if crime_type:
        query += " AND crime_type LIKE ?"
        params.append(f'%{crime_type}%')
    
    cur.execute(query, params)
    rows = cur.fetchall()
    conn.close()
    
    results = [{"area": r[0], "crime": r[1], "lat": r[2], "lng": r[3], "risk": r[4]} for r in rows]
    return jsonify(results)

@app.route("/update-location", methods=["POST"])
@login_required
def update_location():
    data = request.json
    lat = data.get("latitude")
    lng = data.get("longitude")
    
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("INSERT INTO user_locations (user_id, latitude, longitude) VALUES (?,?,?)",
                (session["user_id"], lat, lng))
    conn.commit()
    conn.close()
    
    return jsonify({"status": "success"})

@app.route("/crime-data")
def crime_data():
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("SELECT id, area, crime_type, latitude, longitude, risk_level FROM crime_data")
    rows = cur.fetchall()
    conn.close()
    data = [{"id": r[0], "area": r[1], "crime": r[2], "lat": r[3], "lng": r[4], "risk": r[5]} for r in rows]
    return jsonify(data)

@app.route("/incident-stats")
def incident_stats():
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    months, counts = [], []
    for i in range(5, -1, -1):
        month_start = (datetime.now() - timedelta(days=30*i)).strftime("%Y-%m")
        months.append(month_start)
        cur.execute("SELECT COUNT(*) FROM incidents WHERE strftime('%Y-%m', date_created) = ?", (month_start,))
        counts.append(cur.fetchone()[0])
    conn.close()
    return jsonify({"months": months, "counts": counts})

@app.route("/risk-prediction/<area>")
def risk_prediction(area):
    level, score = predict_risk(area)
    return jsonify({"area": area, "risk": level, "score": score})

@app.route("/contacts-list")
@login_required
def contacts_list():
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("SELECT id, name, email FROM contacts WHERE user_id=?", (session['user_id'],))
    contacts = [{"id": row[0], "name": row[1], "email": row[2]} for row in cur.fetchall()]
    conn.close()
    return jsonify(contacts)

@app.route("/contacts", methods=["POST"])
@login_required
def add_contact():
    name = request.form["name"]
    email = request.form["email"]
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("INSERT INTO contacts (user_id, name, email) VALUES (?,?,?)", (session["user_id"], name, email))
    conn.commit()
    conn.close()
    return jsonify({"status": "added"})

@app.route("/admin/delete-contact/<int:contact_id>", methods=["DELETE"])
@login_required
def delete_contact(contact_id):
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("DELETE FROM contacts WHERE id=? AND user_id=?", (contact_id, session['user_id']))
    conn.commit()
    conn.close()
    return jsonify({"status": "deleted"})

@app.route("/sos", methods=["POST"])
@login_required
def sos():
    data = request.get_json()
    lat = data.get("latitude")
    lng = data.get("longitude")
    
    # Save SOS location
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("INSERT INTO user_locations (user_id, latitude, longitude) VALUES (?,?,?)",
                (session["user_id"], lat, lng))
    
    cur.execute("SELECT email FROM contacts WHERE user_id=?", (session["user_id"],))
    contacts = [row[0] for row in cur.fetchall()]
    conn.commit()
    conn.close()
    
    if contacts:
        map_link = f"https://maps.google.com/?q={lat},{lng}"
        msg = Message("🚨 EMERGENCY SOS ALERT", sender=app.config['MAIL_USERNAME'], recipients=contacts)
        msg.body = f"EMERGENCY ALERT from {session['username']}\nLive Location: {map_link}\nPlease assist immediately.\nTimestamp: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        mail.send(msg)
        return jsonify({"status": "success"})
    return jsonify({"status": "no_contacts"}), 400

@app.route("/report-incident", methods=["POST"])
@login_required
def report_incident():
    area = request.form["area"]
    crime_type = request.form["crime_type"]
    lat = request.form["latitude"]
    lng = request.form["longitude"]
    desc = request.form["description"]
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO incidents (user_id, area, crime_type, latitude, longitude, description) 
        VALUES (?,?,?,?,?,?)
    """, (session["user_id"], area, crime_type, lat, lng, desc))
    
    # Also add to crime_data for heatmap
    risk_level = predict_risk(area)[0]
    cur.execute("""
        INSERT INTO crime_data (area, crime_type, latitude, longitude, risk_level, source) 
        VALUES (?,?,?,?,?,?)
    """, (area, crime_type, lat, lng, risk_level, "user"))
    
    conn.commit()
    conn.close()
    return jsonify({"status": "reported"})

def fetch_nearby(lat, lng, amenity):
    mirrors = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"]
    for radius in (1000, 3000, 6000):  # escalate — catches cases where GPS/Overpass missed a close one
        query = f"""[out:json][timeout:8]; node["amenity"="{amenity}"](around:{radius},{lat},{lng}); out body;"""
        for url in mirrors:
            try:
                response = requests.get(url, params={"data": query}, timeout=10)
                if response.status_code == 200:
                    data = response.json()
                    print(f"[nearby] {amenity} @({lat},{lng}) radius={radius}m via {url.split('/')[2]}: {len(data.get('elements', []))} found")
                    if data.get("elements"):
                        return data
            except Exception as e:
                print(f"[nearby] mirror {url} failed: {e}")
                continue
    return {"elements": []}

@app.route("/nearby/<amenity>/<lat>/<lng>")
def nearby(amenity, lat, lng):
    data = fetch_nearby(float(lat), float(lng), amenity)
    places = [{"lat": elem["lat"], "lon": elem["lon"], "name": elem.get("tags", {}).get("name", f"{amenity.capitalize()}")} for elem in data.get("elements", [])]
    return jsonify(places)

@app.route("/admin/add-crime", methods=["POST"])
@admin_required
def add_crime():
    area = request.form["area"]
    crime_type = request.form["crime_type"]
    lat = request.form["latitude"]
    lng = request.form["longitude"]
    risk = request.form["risk_level"]
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("INSERT INTO crime_data (area, crime_type, latitude, longitude, risk_level, source) VALUES (?,?,?,?,?,?)",
                (area, crime_type, lat, lng, risk, "admin"))
    conn.commit()
    conn.close()
    return jsonify({"status": "added"})

@app.route("/admin/delete-crime/<int:crime_id>", methods=["DELETE"])
@admin_required
def delete_crime(crime_id):
    conn = sqlite3.connect(DATABASE)
    cur = conn.cursor()
    cur.execute("DELETE FROM crime_data WHERE id=?", (crime_id,))
    conn.commit()
    conn.close()
    return jsonify({"status": "deleted"})

if __name__ == "__main__":
    app.run(debug=False, host='0.0.0.0', port=5000)