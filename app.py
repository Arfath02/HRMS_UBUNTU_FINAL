
import os, functools, shutil, logging, time, base64, platform
from datetime import datetime, timedelta
from bson import ObjectId
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, session, flash, abort, make_response, send_file
from pymongo import MongoClient, ASCENDING, DESCENDING, errors
from werkzeug.security import generate_password_hash, check_password_hash
from flask.json.provider import DefaultJSONProvider

class MongoJSONProvider(DefaultJSONProvider):
    def default(self, o):
        if isinstance(o, ObjectId):
            return str(o)
        if isinstance(o, datetime):
            return o.isoformat()
        return super().default(o)

def _calculate_duration(start_date_str, end_date_str):
    """Calculates leave duration excluding Fridays (weekday == 4)."""
    try:
        from datetime import datetime, timedelta
        d1 = datetime.strptime(start_date_str, '%Y-%m-%d')
        d2 = datetime.strptime(end_date_str, '%Y-%m-%d')
        if d1 > d2: return 0
        
        days = 0
        curr = d1
        while curr <= d2:
            if curr.weekday() != 4: # Skip Friday
                days += 1
            curr += timedelta(days=1)
        return days
    except:
        return 0

load_dotenv()

# Logging Configuration — force setup so it works even if Flask pre-configures logging
_log_formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger("hrms")
logger.setLevel(logging.INFO)
logger.propagate = False  # Prevent duplicate logs via root logger

# Remove any handlers already added
for _h in logger.handlers[:]:
    logger.removeHandler(_h)

# File handler — saves all logs to hrms_activity.log
_file_handler = logging.FileHandler("hrms_activity.log", encoding="utf-8")
_file_handler.setFormatter(_log_formatter)
logger.addHandler(_file_handler)

# Console handler — prints logs to terminal
_console_handler = logging.StreamHandler()
_console_handler.setFormatter(_log_formatter)
logger.addHandler(_console_handler)

# Silence noisy MongoDB and Waitress internal logs
logging.getLogger("pymongo").setLevel(logging.WARNING)
logging.getLogger("waitress").setLevel(logging.WARNING)

def create_app():
    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.config['TEMPLATES_AUTO_RELOAD'] = True
    app.json = MongoJSONProvider(app)
    app.secret_key = os.environ.get("SECRET_KEY", "change-me")
    app.jinja_env.autoescape = True
    # allow built-in casting if templates ever use it
    app.jinja_env.globals.update(str=str)

    client = MongoClient(os.environ.get("MONGODB_URI", "mongodb://localhost:27017"))
    db = client[os.environ.get("MONGO_DB_NAME", "hrms_v20")]
    app.db = db

    # Request logging
    @app.before_request
    def start_timer():
        request.start_time = time.perf_counter()

    @app.after_request
    def log_request(response):
        if request.path.startswith('/static'):
            return response
        
        duration = ""
        if hasattr(request, 'start_time'):
            duration = f" ({round((time.perf_counter() - request.start_time) * 1000, 2)}ms)"
            
        user_info = f" [User: {session.get('id')}]" if session.get('user_id') else " [Guest]"
        logger.info(f"{request.remote_addr} - {request.method} {request.path} - {response.status_code}{duration}{user_info}")
        return response

    # Indexes
    try:
        db.users.create_index([("id", ASCENDING)], unique=True)
        db.users.create_index([("email", ASCENDING)], unique=False)
        for coll in [
            "documents","leave_requests","visa_applications","flight_requests",
            "insurance_applications","cab_requests","visas","resignation_requests",
            "candidates","open_positions"
        ]:
            db[coll].create_index([("employee_id", ASCENDING)]) # Optional for these but good for consistency
            db[coll].create_index([("status", ASCENDING)])
            db[coll].create_index([("created_at", ASCENDING)])
    except errors.PyMongoError as e:
        print("Index warning:", e)

    # One-time migration: Lowercase all emails, IDs, and Supervisor IDs
    try:
        all_users = list(db.users.find())
        for user in all_users:
            update_fields = {}
            if user.get("email"):
                update_fields["email"] = user["email"].lower()
            if user.get("id"):
                update_fields["id"] = user["id"].lower()
            if user.get("supervisor"):
                update_fields["supervisor"] = user["supervisor"].lower()
            
            if update_fields:
                db.users.update_one({"_id": user["_id"]}, {"$set": update_fields})
    except Exception as e:
        print("Migration error:", e)

    # Storage Helpers
    def get_employee_storage_path(emp_id, emp_name):
        default_base = "/mnt/hrms_storage/hrms_storage"  # Maps exactly to \\10.30.3.18\it\hrms_storage
        base = os.environ.get("FILE_SERVER_BASE", default_base)

        safe_name = "".join([c for c in emp_name if c.isalnum() or c in (' ', '-', '_')]).strip()
        folder_name = f"{safe_name}_{emp_id}"

        full_path = os.path.join(base, folder_name)
        os.makedirs(full_path, exist_ok=True)
        return full_path

    def get_temp_storage_path(file_name):
        default_temp = "/mnt/hrms_storage/hrms_storage/temp"  # Maps exactly to \\10.30.3.18\it\hrms_storage\temp
        base = os.environ.get("FILE_SERVER_TEMP", default_temp)
        
        os.makedirs(base, exist_ok=True)
        return os.path.join(base, file_name)

    # Helpers
    def login_required(view):
        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            if "user_id" not in session:
                nxt = request.full_path if request.query_string else request.path
                return redirect(url_for("login", next=nxt))
            return view(*args, **kwargs)
        return wrapper

    def current_user():
        uid = session.get("user_id")
        if not uid:
            return None
        return db.users.find_one({"_id": ObjectId(uid)}, {"password_hash": 0})

    def ensure_role(*roles):
        def deco(view):
            @functools.wraps(view)
            def wrapper(*args, **kwargs):
                user = current_user()
                if not user or user.get("role") not in roles:
                    abort(403)
                return view(*args, **kwargs)
            return wrapper
        return deco

    # Seed demo users if none
    if db.users.count_documents({}) == 0:
        demo = [
            {"id":"emp001","name":"John Doe","email":"john.doe@company.com","role":"employee","department":"IT","designation":"Software Engineer","grade":5,"band":"C","password_hash":generate_password_hash("password"),"leave_balance":14,"supervisor":"super001"},
            {"id":"super001","name":"Manager Smith","email":"manager@company.com","role":"supervisor","department":"IT","designation":"IT Manager","grade":10,"band":"B","password_hash":generate_password_hash("password"),"leave_balance":20},
            {"id":"hr001","name":"HR Admin","email":"hr.admin@company.com","role":"hr","department":"Human Resources","designation":"HR Manager","grade":12,"band":"A","password_hash":generate_password_hash("password"),"leave_balance":18},
            {"id":"it001","name":"IT Admin","email":"it.admin@company.com","role":"itadmin","department":"IT","designation":"IT Administrator","grade":9,"band":"B","password_hash":generate_password_hash("password"),"leave_balance":18}
        ]
        try:
            db.users.insert_many(demo, ordered=False)
            logger.info("Demo users seeded.")
        except errors.BulkWriteError as e:
            # Code 11000 is for duplicate key errors. If any error is 11000, 
            # it means another worker likely already seeded the database.
            if any(err['code'] == 11000 for err in e.details.get('writeErrors', [])):
                logger.info("Demo users already seeded by another worker.")
            else:
                logger.error(f"Failed to seed demo users: {e}")
                raise

    # Public
    @app.get("/")
    def root():
        if "user_id" in session:
            return redirect(url_for("dashboard"))
        return redirect(url_for("login"))

    @app.route("/login", methods=["GET","POST"])
    def login():
        if request.method == "POST":
            login_key_b64 = (request.form.get("login") or "").strip()
            password_b64 = request.form.get("password") or ""
            
            try:
                login_key = base64.b64decode(login_key_b64).decode('utf-8')
            except Exception:
                login_key = login_key_b64
                
            try:
                password = base64.b64decode(password_b64).decode('utf-8')
            except Exception:
                password = password_b64
            # Try exact match first, then lowercase for both id and email
            login_key_lower = login_key.lower()
            user = db.users.find_one({"$or":[
                {"id": login_key},
                {"id": login_key_lower},
                {"email": login_key_lower}
            ]})
            if not user or not check_password_hash(user["password_hash"], password):
                logger.warning(f"Failed login attempt for: {login_key}")
                flash("Invalid Employee ID/Email or Password.", "danger")
                return redirect(url_for("login"))
            
            # --- Annual Leave Reset Logic ---
            now = datetime.utcnow()
            joining_date_str = user.get("joining_date") or now.strftime('%Y-%m-%d')
            last_reset_str = user.get("last_reset_date") or joining_date_str
            
            try:
                last_reset = datetime.strptime(last_reset_str, '%Y-%m-%d')
                # Check if it has been at least 1 year since the last reset
                if (now - last_reset).days >= 365:
                    new_reset_date = now.strftime('%Y-%m-%d')
                    db.users.update_one({"_id": user["_id"]}, {"$set": {
                        "leave_balance": 14,
                        "last_reset_date": new_reset_date
                    }})
                    logger.info(f"Annual leave reset to 14 for user {user['id']}")
                    flash("Happy Anniversary! Your leave balance has been reset to 14 days.", "info")
            except Exception as e:
                logger.error(f"Error during leave reset check for {user['id']}: {e}")

            db.users.update_one({"_id": user["_id"]}, {"$set": {"is_online": True}})
            logger.info(f"User login successful: {user['id']} ({user['role']})")
            session.update({
                "user_id": str(user["_id"]),
                "id": user["id"],
                "name": user["name"],
                "email": user.get("email", ""),
                "role": user["role"]
            })
            return redirect(request.args.get("next") or url_for("dashboard"))
        return render_template("auth/login.html")

    @app.get("/logout")
    def logout():
        uid = session.get("user_id")
        if uid:
            user_id = session.get("id")
            logger.info(f"User logout: {user_id}")
            db.users.update_one({"_id": ObjectId(uid)}, {"$set": {"is_online": False}})
        session.clear()
        return redirect(url_for("login"))

    @app.post("/edit-profile")
    @login_required
    def edit_profile():
        u = current_user()
        name = request.form.get("name")
        email = (request.form.get("email") or "").lower()
        
        if not name or not email:
            flash("Name and email are required.", "danger")
            return redirect(request.referrer or url_for("dashboard"))
            
        db.users.update_one({"_id": u["_id"]}, {"$set": {"name": name, "email": email}})
        session["name"] = name
        session["email"] = email
        flash("Profile updated successfully.", "success")
        return redirect(request.referrer or url_for("dashboard"))

    @app.post("/change-password")
    @login_required
    def change_password():
        u = current_user()
        # Direct lookup to get password_hash (current_user helper excludes it)
        user_in_db = db.users.find_one({"_id": u["_id"]})
        
        curr_pass = request.form.get("current_password")
        new_pass = request.form.get("new_password")
        conf_pass = request.form.get("confirm_password")
        
        if not curr_pass or not new_pass or not conf_pass:
            flash("All password fields are required.", "danger")
            return redirect(request.referrer or url_for("dashboard"))
            
        if not check_password_hash(user_in_db["password_hash"], curr_pass):
            flash("Current password is incorrect.", "danger")
            return redirect(request.referrer or url_for("dashboard"))
            
        if new_pass != conf_pass:
            flash("New passwords do not match.", "danger")
            return redirect(request.referrer or url_for("dashboard"))
            
        db.users.update_one({"_id": u["_id"]}, {"$set": {"password_hash": generate_password_hash(new_pass)}})
        flash("Password changed successfully.", "success")
        return redirect(request.referrer or url_for("dashboard"))

    # Dashboard redirect by role
    @app.get("/dashboard")
    @login_required
    def dashboard():
        return redirect(url_for("employee_my_info"))

    @app.context_processor
    def inject_pending_counts():
        if "user_id" not in session:
            return dict(pending_counts={"total": 0, "categories": {}})
        
        role = session.get("role")
        user_id = session.get("id")
        counts = {"total": 0, "categories": {}}
        
        colls = {
            "visa": "visa_applications",
            "flight": "flight_requests",
            "cab": "cab_requests",
            "resignation": "resignation_requests"
        }
        
        if role == "supervisor":
            team_ids = [u["id"] for u in db.users.find({"supervisor": user_id}, {"id": 1})]
            for cat, coll in colls.items():
                c = db[coll].count_documents({"employee_id": {"$in": team_ids}, "status": "Pending"})
                counts["categories"][cat] = c
                counts["total"] += c
        elif role in ["hr", "itadmin"]:
            cleanup_rejected_docs() # Trigger cleanup
            for cat, coll in colls.items():
                # HR sees SupervisorApproved for all these modules
                c = db[coll].count_documents({"status": "SupervisorApproved"})
                counts["categories"][cat] = c
                counts["total"] += c
                
        return dict(pending_counts=counts)

    # ---------------- Employee pages ----------------
    # ---------------- Helpers ----------------
    def _get_it_dashboard_data(filters=None):
        from collections import defaultdict
        filters = filters or {}
        today = datetime.utcnow()
        months = []
        for i in range(11, -1, -1):
            m = today.month - i
            y = today.year
            while m <= 0:
                m += 12
                y -= 1
            months.append(f"{y}-{m:02d}")
            
        # Base query filters
        user_query = {}
        if filters.get("department"): user_query["department"] = filters["department"]
        if filters.get("supervisor"): user_query["supervisor"] = filters["supervisor"]
        
        joins_map = defaultdict(int)
        for u in db.users.find(user_query, {"joining_date": 1, "_id": 1}):
            jd = u.get("joining_date")
            if not jd:
                # Fallback to _id generation time if joining_date is missing
                jd = u["_id"].generation_time.strftime('%Y-%m')
            joins_map[jd[:7]] += 1
            
        # Resignations (we might need to join with users to filter by dept/supervisor)
        # For simplicity, we'll fetch matching user IDs
        matching_users = [u["id"] for u in db.users.find(user_query, {"id": 1})]
        res_query = {"status": "Approved", "employee_id": {"$in": matching_users}}
        
        res_map = defaultdict(int)
        for r in db.resignation_requests.find(res_query, {"date": 1}):
            rd = r.get("date")
            if rd: res_map[rd[:7]] += 1
            
        leave_query = {"employee_id": {"$in": matching_users}}
        leave_types_map = defaultdict(int)
        leave_monthly_map = defaultdict(int)
        for l in db.leave_requests.find(leave_query, {"type": 1, "from_date": 1}):
            lt = l.get("type", "Annual")
            leave_types_map[lt] += 1
            ld = l.get("from_date")
            if ld: leave_monthly_map[ld[:7]] += 1
            
        return {
            "months": months,
            "joins": [joins_map.get(m, 0) for m in months],
            "resignations": [res_map.get(m, 0) for m in months],
            "leave_types": dict(leave_types_map),
            "leave_monthly": [leave_monthly_map.get(m, 0) for m in months]
        }

    def _get_hr_stats():
        pending_hr = 0
        for coll in ["leave_requests", "visa_applications", "flight_requests", "cab_requests", "resignation_requests"]:
            pending_hr += db[coll].count_documents({"status": "SupervisorApproved"})
        
        # Documents go directly to HR as 'Pending'
        pending_docs = db.documents.count_documents({"status": "Pending"})
        pending_hr += pending_docs
        
        return {
            "total_employees": db.users.count_documents({}),
            "pending_hr": pending_hr,
            "pending_docs": pending_docs
        }

    def _get_accrued_leave(user):
        """Calculates accrued annual leave: 1.16 days (14/12) per month since joining."""
        try:
            join_date_str = user.get('joining_date')
            if not join_date_str: return user.get('leave_balance', 0)
            
            join_dt = datetime.strptime(join_date_str, '%Y-%m-%d')
            now = datetime.utcnow()
            
            # Months completed
            months = (now.year - join_dt.year) * 12 + (now.month - join_dt.month)
            if now.day < join_dt.day: months -= 1 # Only count full months
            
            # Max 12 months for calculation (if within first year) or handle multi-year?
            annual_quota = 14.0
            accrued = max(0.0, months * (annual_quota / 12.0))
            return round(float(min(annual_quota, accrued)), 2)
        except:
            return 0.0

    def _get_leave_balances(user):
        """Returns {annual_accrued, annual_available, annual_net_available, sick_available} based on accrual and history."""
        if not user: return {"annual_accrued": 0.0, "annual_available": 0.0, "annual_net_available": 0.0, "sick_available": 14}
        
        accrued_total = _get_accrued_leave(user)
        
        # Helper to sum paid days for a query
        def _get_paid_days(query):
            total = 0
            for r in db.leave_requests.find(query):
                if r.get("from_date") and r.get("to_date"):
                    # Use stored paid_days if available, otherwise fallback to duration
                    # We use .get('paid_days') first as it's the more accurate source
                    pd = r.get("paid_days")
                    if pd is not None:
                        total += float(pd)
                    else:
                        total += float(_calculate_duration(r["from_date"], r["to_date"]))
            return total

        # Approved Annual
        approved_annual_paid = _get_paid_days({"employee_id": user["id"], "type": "Annual Leave", "status": "Approved"})
        
        # Pending Annual (includes SupervisorApproved)
        pending_annual_paid = _get_paid_days({"employee_id": user["id"], "type": "Annual Leave", "status": {"$in": ["Pending", "SupervisorApproved"]}})
        
        # Approved Sick
        approved_sick_paid = _get_paid_days({"employee_id": user["id"], "type": "Sick Leave", "status": "Approved"})
        
        # Pending Sick
        pending_sick_paid = _get_paid_days({"employee_id": user["id"], "type": "Sick Leave", "status": {"$in": ["Pending", "SupervisorApproved"]}})
        
        return {
            "annual_accrued": accrued_total,
            "annual_available": round(float(max(0, accrued_total - approved_annual_paid)), 2),
            "annual_net_available": round(float(max(0, accrued_total - approved_annual_paid - pending_annual_paid)), 2),
            "sick_available": max(0, 14 - approved_sick_paid),
            "sick_net_available": max(0, 14 - approved_sick_paid - pending_sick_paid)
        }

    def get_employee_stats(emp_id):
        # Count all pending and approved requests
        pending = 0
        approved = 0
        pending_leave_days = 0
        for coll in ["leave_requests", "visa_applications", "flight_requests", "cab_requests", "resignation_requests"]:
            q = {"employee_id": emp_id, "status": {"$in": ["Pending", "SupervisorApproved"]}}
            pending += db[coll].count_documents(q)
            approved += db[coll].count_documents({"employee_id": emp_id, "status": "Approved"})
            if coll == "leave_requests":
                pending_leave_days = sum(r.get("days", 0) for r in db.leave_requests.find(q))
        
        docs_count = db.documents.count_documents({"employee_id": emp_id})
        user = db.users.find_one({"id": emp_id})
        balances = _get_leave_balances(user)

        return {
            "pending_requests": pending,
            "approved_requests": approved,
            "pending_leave_days": pending_leave_days,
            "docs_count": docs_count,
            "accrued_annual": balances["annual_accrued"],
            "annual_available": balances["annual_available"],
            "annual_net_available": balances["annual_net_available"],
            "sick_available": balances["sick_available"],
            "sick_net_available": balances["sick_net_available"]
        }

    @app.get("/employee/my-info")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_my_info():
        user = current_user()
        stats = get_employee_stats(user["id"])
        return render_template("employee/my_info.html", user=user, stats=stats)

    # Documents (employee)
    @app.get("/employee/documents")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_documents():
        user = current_user()
        stats = get_employee_stats(user["id"])
        docs = list(db.documents.find({"employee_id": user["id"]}).sort("upload_date", ASCENDING))
        return render_template("employee/documents.html", user=user, docs=docs, stats=stats)

    @app.post("/employee/documents/upload")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_documents_upload():
        u = current_user()
        f = request.form
        name = f.get("name"); dtype = f.get("type")
        file = request.files.get("file")
        
        if not name or not dtype or not file or file.filename == "":
            flash("Document name, type, and file are required.", "danger")
            return redirect(url_for("employee_documents"))
        
        # Save to temporary storage
        try:
            file_name = f"{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{file.filename}"
            temp_path = get_temp_storage_path(file_name)
            file.save(temp_path)
            server_path = temp_path
        except Exception as e:
            flash(f"Error saving file to temporary storage: {str(e)}", "danger")
            return redirect(url_for("employee_documents"))
            
        initial_status = "Pending"
        
        # Validation: File Type and Size
        allowed_exts = {'pdf', 'png', 'jpg', 'jpeg'}
        ext = file.filename.rsplit('.', 1)[1].lower() if '.' in file.filename else ''
        if ext not in allowed_exts:
            flash("Invalid file type. Only PDF, PNG, JPG, JPEG are allowed.", "danger")
            return redirect(url_for("employee_documents"))
            
        file.seek(0, 2) # Seek to end
        size = file.tell()
        file.seek(0) # Reset to beginning
        if size > 3 * 1024 * 1024:
            flash("File size exceeds 3MB limit.", "danger")
            return redirect(url_for("employee_documents"))
        db.documents.insert_one({
            "employee_id": u["id"],
            "name": name, "type": dtype,
            "doc_number": f.get("doc_number"),
            "nationality": f.get("nationality"),
            "passport_type": f.get("passport_type"),
            "visa_type": f.get("visa_type"),
            "country": f.get("country"),
            "issue_date": f.get("issue_date"),
            "expiry_date": f.get("expiry_date"),
            "upload_date": datetime.utcnow().strftime('%Y-%m-%d'),
            "status": initial_status,
            "file_name": file_name,
            "file_server_path": server_path,
            "created_at": datetime.utcnow()
        })
        logger.info(f"User {u['id']} uploaded document: {name} ({dtype})")
        flash("Document uploaded successfully.", "success")
        return redirect(url_for("employee_documents"))

    # Leave
    @app.get("/employee/leave")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_leave_list():
        u = current_user()
        stats = get_employee_stats(u["id"])
        items = list(db.leave_requests.find({"employee_id": u["id"]}).sort("created_at", ASCENDING))
        return render_template("employee/leave_list.html", user=u, items=items, stats=stats)

    @app.post("/employee/leave/new")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_leave_new():
        u = current_user(); f = request.form
        from_date = f.get("from_date")
        to_date = f.get("to_date")
        
        # Prevent past dates
        today_str = datetime.utcnow().strftime('%Y-%m-%d')
        if from_date < today_str:
            flash("You cannot apply for leave in the past.", "danger")
            return redirect(url_for("employee_leave_list"))
            
        try:
            d1 = datetime.strptime(from_date, '%Y-%m-%d')
            d2 = datetime.strptime(to_date, '%Y-%m-%d')
            if d1 > d2:
                flash("Error: To Date must be on or after From Date.", "danger")
                return redirect(url_for("employee_leave_list"))
            
            duration = _calculate_duration(from_date, to_date)
            if duration <= 0:
                flash("Error: Selected date range consists only of Fridays (holidays).", "warning")
                return redirect(url_for("employee_leave_list"))
        except Exception:
            flash("Invalid date format provided.", "danger")
            return redirect(url_for("employee_leave_list"))
            
        leave_type = f.get("type", "Annual Leave")
        balances = _get_leave_balances(u)
        
        # Handle Splitting Logic
        paid_days = duration
        unpaid_days = 0
        msg = f"Leave request for {duration} days submitted."

        if leave_type == "Annual Leave":
            avail = balances["annual_net_available"]
            if duration > avail:
                paid_days = float(max(0, avail))
                unpaid_days = float(duration - paid_days)
                msg = f"Leave split: {paid_days} days Annual + {unpaid_days} days Unpaid. Total: {duration} days."
        elif leave_type == "Sick Leave":
            avail = balances["sick_net_available"]
            if duration > avail:
                paid_days = float(max(0, avail))
                unpaid_days = float(duration - paid_days)
                msg = f"Sick Leave split: {paid_days} days Sick + {unpaid_days} days Unpaid. Total: {duration} days."

        initial_status = "Pending" if u.get("supervisor") else "SupervisorApproved"
        
        app.db.leave_requests.insert_one({
            "employee_id": u["id"],
            "type": leave_type,
            "from_date": from_date,
            "to_date": to_date,
            "days": duration,
            "paid_days": paid_days,
            "unpaid_days": unpaid_days,
            "reason": f.get("reason"),
            "status": initial_status,
            "applied_date": datetime.utcnow().strftime('%Y-%m-%d'),
            "created_at": datetime.utcnow()
        })
        flash(msg, "info")
        return redirect(url_for("employee_leave_list"))

    @app.post("/employee/leave/cancel/<rid>")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_leave_cancel(rid):
        u = current_user()
        # Only allow cancelling if status is Pending or SupervisorApproved
        res = db.leave_requests.update_one(
            {"_id": ObjectId(rid), "employee_id": u["id"], "status": {"$in": ["Pending", "SupervisorApproved"]}},
            {"$set": {"status": "Cancelled"}}
        )
        if res.modified_count > 0:
            logger.info(f"User {u['id']} cancelled leave request {rid}")
            flash("Leave request cancelled successfully.", "success")
        else:
            flash("Could not cancel request (it may have been processed or not found).", "danger")
        return redirect(url_for("employee_leave_list"))

    # Visa applications (employee)
    @app.get("/employee/visa")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_visa_list():
        u = current_user()
        stats = get_employee_stats(u["id"])
        items = list(db.visa_applications.find({"employee_id": u["id"]}).sort("created_at", ASCENDING))
        return render_template("employee/visa_list.html", user=u, items=items, stats=stats)

    @app.post("/employee/visa/new")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_visa_new():
        u = current_user(); f = request.form
        initial_status = "Pending" if u.get("supervisor") else "SupervisorApproved"
        db.visa_applications.insert_one({
            "employee_id": u["id"],
            "type": f.get("type"),
            "country": f.get("country"),
            "reason": f.get("reason"),
            "status": initial_status,
            "created_at": datetime.utcnow()
        })
        logger.info(f"User {u['id']} submitted visa application: {f.get('type')} for {f.get('country')}")
        flash("Visa application submitted.", "success")
        return redirect(url_for("employee_visa_list"))

    # Flight
    @app.get("/employee/flights")
    @login_required
    def employee_flight_list():
        items = list(db.flights.find({"employee_id": session["id"]}).sort("created_at", DESCENDING))
        return render_template("employee/flight_list.html", items=items)

    # Removed employee_flight_new logic as HR handles flights directly

    # Insurance (new)
    @app.get("/employee/insurance")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_insurance_list():
        u = current_user()
        stats = get_employee_stats(u["id"])
        items = list(db.insurance_applications.find({"employee_id": u["id"]}).sort("created_at", ASCENDING))
        return render_template("employee/insurance_list.html", user=u, items=items, stats=stats)

    @app.post("/employee/insurance/new")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_insurance_new():
        u = current_user(); f = request.form
        initial_status = "Pending" if u.get("supervisor") else "SupervisorApproved"
        db.insurance_applications.insert_one({
            "employee_id": u["id"],
            "coverage_type": f.get("coverage_type"),
            "dependents": int(f.get("dependents") or 0),
            "notes": f.get("notes"),
            "status": initial_status,
            "created_at": datetime.utcnow()
        })
        logger.info(f"User {u['id']} submitted insurance application: {f.get('coverage_type')}")
        flash("Insurance application submitted.", "success")
        return redirect(url_for("employee_insurance_list"))

    # Cab
    @app.get("/employee/cab")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_cab_list():
        u = current_user()
        stats = get_employee_stats(u["id"])
        items = list(db.cab_requests.find({"employee_id": u["id"]}).sort("created_at", ASCENDING))
        return render_template("employee/cab_list.html", user=u, items=items, stats=stats)

    @app.post("/employee/cab/new")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_cab_new():
        u = current_user(); f = request.form
        initial_status = "Pending" if u.get("supervisor") else "SupervisorApproved"
        db.cab_requests.insert_one({
            "employee_id": u["id"],
            "date": f.get("date"),
            "time": f.get("time"),
            "origin": f.get("origin"),
            "destination": f.get("destination"),
            "reason": f.get("reason"),
            "status": initial_status,
            "created_at": datetime.utcnow(),
            "driver": None
        })
        logger.info(f"User {u['id']} submitted cab request: {f.get('origin')} to {f.get('destination')}")
        flash("Cab request submitted.", "success")
        return redirect(url_for("employee_cab_list"))

    # Resignation
    @app.get("/employee/resignation")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_resignation_list():
        u = current_user()
        stats = get_employee_stats(u["id"])
        items = list(db.resignation_requests.find({"employee_id": u["id"]}).sort("created_at", ASCENDING))
        return render_template("employee/resignation_list.html", user=u, items=items, stats=stats)

    @app.post("/employee/resignation/new")
    @login_required
    @ensure_role("employee","supervisor","hr","itadmin")
    def employee_resignation_new():
        u = current_user(); f = request.form
        initial_status = "Pending" if u.get("supervisor") else "SupervisorApproved"
        
        duration = int(f.get("duration", 60))
        # Ensure at least 60 days unless special role
        if u.get('role') not in ['supervisor', 'hr', 'itadmin'] and duration < 55: # Allow some buffer
            duration = 60
            
        last_working_date = f.get("date")
        if not last_working_date:
            now = datetime.utcnow()
            last_working_date = (now + timedelta(days=duration)).strftime('%Y-%m-%d')
            
        db.resignation_requests.insert_one({
            "employee_id": u["id"],
            "date": last_working_date,
            "duration_days": duration,
            "subject": f.get("subject", "Resignation"),
            "content": f.get("content"),
            "reason": f.get("content")[:100] + "...", # Keep reason as a snippet for lists
            "status": initial_status,
            "created_at": datetime.utcnow()
        })
        logger.info(f"User {u['id']} submitted resignation request.")
        flash("Resignation request submitted.", "success")
        return redirect(url_for("employee_resignation_list"))

    # ---------------- Supervisor ----------------
    @app.get("/supervisor/my-info")
    @login_required
    @ensure_role("supervisor")
    def supervisor_my_info():
        user = current_user()
        team = list(db.users.find({"supervisor": user["id"]}, {"password_hash": 0}))
        team_ids = [u["id"] for u in team]
        
        # Calculate team-wide stats
        team_pending = 0
        team_history = 0
        colls = ["leave_requests", "visa_applications", "flight_requests", "cab_requests", "insurance_applications", "resignation_requests"]
        for coll in colls:
            team_pending += db[coll].count_documents({"employee_id": {"$in": team_ids}, "status": "Pending"})
            team_history += db[coll].count_documents({"employee_id": {"$in": team_ids}, "status": {"$in": ["Approved", "Rejected", "SupervisorApproved"]}})
            
        team_stats = {
            "size": len(team),
            "pending": team_pending,
            "history": team_history,
            "docs": db.documents.count_documents({"employee_id": {"$in": team_ids}})
        }
        return render_template("supervisor/my_info.html", user=user, team=team, team_stats=team_stats)

    @app.get("/supervisor/approvals")
    @login_required
    @ensure_role("supervisor")
    def supervisor_approvals():
        sup = current_user()
        team_ids = list({u["id"] for u in db.users.find({"supervisor": sup["id"]}, {"id":1})})
        
        def _attach_info(data_dict):
            for cat in data_dict:
                for item in data_dict[cat]:
                    u = db.users.find_one({"id": item.get("employee_id")})
                    if u:
                        item["employee_name"] = u.get("name")
                        item["current_balance"] = u.get("leave_balance", 14)
            return data_dict

        pending_data = {
            "leave": list(db.leave_requests.find({"employee_id":{"$in":team_ids},"status":"Pending"})),
            "visa": list(db.visa_applications.find({"employee_id":{"$in":team_ids},"status":"Pending"})),
            "flight": list(db.flight_requests.find({"employee_id":{"$in":team_ids},"status":"Pending"})),
            "cab": list(db.cab_requests.find({"employee_id":{"$in":team_ids},"status":"Pending"})),
            "insurance": list(db.insurance_applications.find({"employee_id":{"$in":team_ids},"status":"Pending"})),
            "resignation": list(db.resignation_requests.find({"employee_id":{"$in":team_ids},"status":"Pending"}))
        }
        pending_data = _attach_info(pending_data)
        
        history_data = {
            "leave": list(db.leave_requests.find({"employee_id":{"$in":team_ids},"status":{"$in":["SupervisorApproved", "Approved", "Rejected"]}})),
            "visa": list(db.visa_applications.find({"employee_id":{"$in":team_ids},"status":{"$in":["SupervisorApproved", "Approved", "Rejected"]}})),
            "flight": list(db.flight_requests.find({"employee_id":{"$in":team_ids},"status":{"$in":["SupervisorApproved", "Approved", "Rejected"]}})),
            "cab": list(db.cab_requests.find({"employee_id":{"$in":team_ids},"status":{"$in":["SupervisorApproved", "Approved", "Rejected"]}})),
            "insurance": list(db.insurance_applications.find({"employee_id":{"$in":team_ids},"status":{"$in":["SupervisorApproved", "Approved", "Rejected"]}})),
            "resignation": list(db.resignation_requests.find({"employee_id":{"$in":team_ids},"status":{"$in":["SupervisorApproved", "Approved", "Rejected"]}}))
        }
        history_data = _attach_info(history_data)

        return render_template("supervisor/approvals.html", pending_data=pending_data, history_data=history_data)

    @app.post("/supervisor/approve/<req_type>/<rid>")
    @login_required
    @ensure_role("supervisor")
    def supervisor_approve(req_type, rid):
        coll = {"leave":"leave_requests","visa":"visa_applications","flight":"flight_requests","cab":"cab_requests","insurance":"insurance_applications","resignation":"resignation_requests"}.get(req_type)
        if not coll: abort(404)
        update_data = {"status": "SupervisorApproved"}
        if req_type == "resignation":
            new_date = request.form.get("new_date")
            if new_date:
                update_data["date"] = new_date
                # Recalculate duration_days based on selected date
                req = app.db[coll].find_one({"_id": ObjectId(rid)})
                if req:
                    start_dt = req.get("created_at") or datetime.utcnow()
                    try:
                        end_dt = datetime.strptime(new_date, '%Y-%m-%d')
                        diff = (end_dt - start_dt).days
                        update_data["duration_days"] = max(0, diff)
                    except: pass
        app.db[coll].update_one({"_id": ObjectId(rid)}, {"$set": update_data})
        logger.info(f"Supervisor {session.get('id')} approved {req_type} request {rid}")
        flash("Forwarded to HR.", "success")
        return redirect(url_for("supervisor_approvals"))

    @app.post("/supervisor/reject/<req_type>/<rid>")
    @login_required
    @ensure_role("supervisor")
    def supervisor_reject(req_type, rid):
        coll = {"leave":"leave_requests","visa":"visa_applications","flight":"flight_requests","cab":"cab_requests","insurance":"insurance_applications","resignation":"resignation_requests"}.get(req_type)
        if not coll: abort(404)
        rejection_reason = request.form.get("rejection_reason", "")
        update_data = {"status": "Rejected"}
        if rejection_reason:
            update_data["rejection_reason"] = rejection_reason
        app.db[coll].update_one({"_id": ObjectId(rid)}, {"$set": update_data})
        flash("Rejected.", "warning")
        return redirect(url_for("supervisor_approvals"))

    # ---------------- Employee Requests View ----------------
    @app.get("/employee-requests/<emp_id>")
    @login_required
    def view_employee_requests(emp_id):
        # Access control: Must be HR, IT Admin, or the employee's supervisor
        viewer_role = session.get("role")
        viewer_id = session.get("id")
        
        target_emp = app.db.users.find_one({"id": emp_id}, {"password_hash": 0})
        if not target_emp:
            abort(404)
            
        if viewer_role not in ["hr", "itadmin"] and target_emp.get("supervisor") != viewer_id:
            abort(403)
            
        # Fetch all requests for this employee
        requests_data = {
            "leave": list(app.db.leave_requests.find({"employee_id": emp_id}).sort("created_at", DESCENDING)),
            "visa": list(app.db.visa_applications.find({"employee_id": emp_id}).sort("created_at", DESCENDING)),
            "flight": list(app.db.flight_requests.find({"employee_id": emp_id}).sort("created_at", DESCENDING)),
            "cab": list(app.db.cab_requests.find({"employee_id": emp_id}).sort("created_at", DESCENDING)),
            "insurance": list(app.db.insurance_applications.find({"employee_id": emp_id}).sort("created_at", DESCENDING)),
            "resignation": list(app.db.resignation_requests.find({"employee_id": emp_id}).sort("created_at", DESCENDING)),
            "documents": list(app.db.documents.find({"employee_id": emp_id}).sort("upload_date", DESCENDING))
        }
        
        return render_template("hr/view_employee_requests.html", target_emp=target_emp, requests_data=requests_data)

    # ---------------- HR Directory ----------------
    @app.get("/hr/directory")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_directory():
        user = current_user()
        # Filter to only show people reporting to the logged-in user
        users = list(db.users.find({"supervisor": user["id"]}, {"password_hash": 0}).sort("id", ASCENDING))
        stats = get_employee_stats(user["id"])
        return render_template("hr/employee_directory.html", users=users, user=user, stats=stats)
        
    @app.get("/hr/onboarding")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_onboarding():
        if app.db.candidates.count_documents({}) < 10:
            # Seed way more candidates if sparse
            initial_candidates = [
                {"name": "Sarah Jenkins", "role": "Product Manager", "stage": "Offered", "source": "LinkedIn", "rating": 5, "applied_date": "2 days ago", "created_at": datetime.now()},
                {"name": "Michael Chen", "role": "Cloud Architect", "stage": "Interview", "source": "Referral", "rating": 4, "applied_date": "1 week ago", "created_at": datetime.now()},
                {"name": "Emily Rodriguez", "role": "UI Designer", "stage": "Technical", "source": "Indeed", "rating": 3, "applied_date": "Yesterday", "created_at": datetime.now()},
                {"name": "David Kim", "role": "Product Manager", "stage": "Applied", "source": "Company Site", "rating": 2, "applied_date": "3 hours ago", "created_at": datetime.now()},
                {"name": "Aisha Khan", "role": "Cloud Architect", "stage": "Screening", "source": "LinkedIn", "rating": 4, "applied_date": "5 days ago", "created_at": datetime.now()},
                {"name": "Robert Taylor", "role": "Full Stack Dev", "stage": "Technical", "source": "Glassdoor", "rating": 4, "applied_date": "4 days ago", "created_at": datetime.now()},
                {"name": "Lisa Wang", "role": "QA Lead", "stage": "Managerial", "source": "Referral", "rating": 5, "applied_date": "1 day ago", "created_at": datetime.now()},
                {"name": "James Wilson", "role": "Product Manager", "stage": "Screening", "source": "LinkedIn", "rating": 3, "applied_date": "6 days ago", "created_at": datetime.now()},
                {"name": "Maria Garcia", "role": "UI Designer", "stage": "Applied", "source": "Indeed", "rating": 0, "applied_date": "10 mins ago", "created_at": datetime.now()},
                {"name": "Kevin Lee", "role": "Cloud Architect", "stage": "Interview", "source": "LinkedIn", "rating": 4, "applied_date": "3 days ago", "created_at": datetime.now()}
            ]
            app.db.candidates.insert_many(initial_candidates)

        candidates = []
        for c in app.db.candidates.find().sort("created_at", -1).limit(5):
            c["id"] = str(c["_id"])
            candidates.append(c)
            
        # Source Distribution
        sources = list(app.db.candidates.aggregate([
            {"$group": {"_id": "$source", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]))
            
        stats = {
            "total_candidates": app.db.candidates.count_documents({}),
            "open_positions_count": app.db.open_positions.count_documents({"status": "Open"}),
            "screening": app.db.candidates.count_documents({"stage": "Screening"}),
            "interview": app.db.candidates.count_documents({"stage": "Interview"}),
            "technical": app.db.candidates.count_documents({"stage": "Technical"}),
            "managerial": app.db.candidates.count_documents({"stage": "Managerial"}),
            "offered": app.db.candidates.count_documents({"stage": "Offered"}),
            "sources": sources,
            "velocity": "12.5 Days",
            "acceptance_rate": "92%"
        }
        
        open_positions = []
        for p in app.db.open_positions.find({"status": "Open"}).sort("created_at", -1).limit(5):
            p["id"] = str(p["_id"])
            open_positions.append(p)

        return render_template("hr/onboarding.html", candidates=candidates, stats=stats, open_positions=open_positions)

    @app.get("/hr/candidates")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_candidates():
        candidates = []
        for c in app.db.candidates.find().sort("created_at", -1):
            c["id"] = str(c["_id"])
            candidates.append(c)
        return render_template("hr/candidates.html", candidates=candidates)

    @app.post("/hr/candidates/add")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_add_candidate():
        name = request.form.get("name")
        role = request.form.get("role")
        source = request.form.get("source")
        
        if not name or not role:
            flash("Name and Role are required", "error")
            return redirect(request.referrer or url_for('hr_candidates'))
            
        new_candidate = {
            "name": name,
            "role": role,
            "source": source,
            "stage": "Screening",
            "rating": 0,
            "applied_date": "Just now",
            "created_at": datetime.now()
        }
        app.db.candidates.insert_one(new_candidate)
        flash(f"Candidate {name} added successfully!", "success")
        return redirect(url_for('hr_candidates'))

    @app.get("/hr/open-positions")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_open_positions():
        if app.db.open_positions.count_documents({}) == 0:
            # Seed some initial data if empty
            initial_positions = [
                {"title": "Product Manager", "dept": "Product", "status": "Open", "applicants": 12, "created_at": datetime.now()},
                {"title": "Cloud Architect", "dept": "Engineering", "status": "Open", "applicants": 5, "created_at": datetime.now()},
                {"title": "UI Designer", "dept": "Design", "status": "Closed", "applicants": 28, "created_at": datetime.now()},
                {"title": "HR Manager", "dept": "HR", "status": "Open", "applicants": 3, "created_at": datetime.now()},
                {"title": "Full Stack Dev", "dept": "Engineering", "status": "On Hold", "applicants": 45, "created_at": datetime.now()},
                {"title": "QA Lead", "dept": "Engineering", "status": "Open", "applicants": 7, "created_at": datetime.now()}
            ]
            app.db.open_positions.insert_many(initial_positions)
            
        positions = []
        for p in app.db.open_positions.find().sort("created_at", -1):
            p["id"] = str(p["_id"])
            positions.append(p)
            
        return render_template("hr/open_positions.html", positions=positions)

    @app.post("/hr/open-positions/add")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_add_position():
        title = request.form.get("title")
        dept = request.form.get("dept")
        
        if not title:
            flash("Job Title is required", "error")
            return redirect(url_for('hr_open_positions'))
            
        new_position = {
            "title": title,
            "dept": dept,
            "status": "Open",
            "applicants": 0,
            "created_at": datetime.now()
        }
        app.db.open_positions.insert_one(new_position)
        flash(f"Position '{title}' posted successfully!", "success")
        return redirect(url_for('hr_open_positions'))

    @app.post("/hr/candidates/edit/<oid>")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_edit_candidate(oid):
        name = request.form.get("name")
        role = request.form.get("role")
        stage = request.form.get("stage")
        source = request.form.get("source")
        rating = int(request.form.get("rating", 0))
        
        app.db.candidates.update_one(
            {"_id": ObjectId(oid)},
            {"$set": {
                "name": name,
                "role": role,
                "stage": stage,
                "source": source,
                "rating": rating
            }}
        )
        flash("Candidate updated successfully", "success")
        return redirect(url_for('hr_candidates'))

    @app.post("/hr/candidates/delete/<oid>")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_delete_candidate(oid):
        app.db.candidates.delete_one({"_id": ObjectId(oid)})
        flash("Candidate record deleted", "info")
        return redirect(url_for('hr_candidates'))

    @app.post("/hr/open-positions/edit/<oid>")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_edit_position(oid):
        title = request.form.get("title")
        dept = request.form.get("dept")
        status = request.form.get("status")
        
        app.db.open_positions.update_one(
            {"_id": ObjectId(oid)},
            {"$set": {
                "title": title,
                "dept": dept,
                "status": status
            }}
        )
        flash("Position updated successfully", "success")
        return redirect(url_for('hr_open_positions'))

    @app.post("/hr/open-positions/delete/<oid>")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_delete_position(oid):
        app.db.open_positions.delete_one({"_id": ObjectId(oid)})
        flash("Position deleted", "info")
        return redirect(url_for('hr_open_positions'))

    # ---------------- IT Admin ----------------
    @app.route("/it/dashboard", methods=["GET", "POST"])
    @login_required
    @ensure_role("hr", "itadmin")
    def it_dashboard():
        filters = {}
        if request.method == "POST":
            filters = {
                "supervisor": request.form.get("supervisor"),
                "department": request.form.get("department")
            }
        
        stats = _get_hr_stats()
        chart_data = _get_it_dashboard_data(filters)
        
        # For the filter dropdowns
        all_users = list(db.users.find({}, {"department": 1, "name": 1, "id": 1, "role": 1, "supervisor": 1}))
        
        # 1. Departments from all users
        departments = sorted(list(set(u.get("department") for u in all_users if u.get("department"))))
        
        # 2. Supervisors: Anyone with role in ['supervisor', 'hr', 'itadmin'] 
        #    PLUS anyone mentioned in the 'supervisor' field of any user
        supervisor_ids = {u["id"] for u in all_users if u.get("role") in ["supervisor", "hr", "itadmin"]}
        supervisor_ids.update(u.get("supervisor") for u in all_users if u.get("supervisor"))
        
        id_to_user = {u["id"]: u for u in all_users}
        supervisors = sorted([
            {"id": sid, "name": id_to_user.get(sid, {}).get("name", sid), "department": id_to_user.get(sid, {}).get("department", "")} 
            for sid in supervisor_ids if sid
        ], key=lambda x: x["name"])
        
        return render_template("itadmin/dashboard_sub.html", 
                               stats=stats, 
                               chart_data=chart_data, 
                               filters=filters,
                               supervisors=supervisors,
                               departments=departments)

    @app.get("/it/employees")
    @login_required
    @ensure_role("hr", "itadmin")
    def it_employees():
        users = list(db.users.find({}, {"password_hash": 0}).sort("id", ASCENDING))
        supervisors = list(db.users.find({"role": {"$in": ["supervisor", "hr", "itadmin"]}}, {"id": 1, "name": 1}).sort("name", 1))
        stats = _get_hr_stats()
        return render_template("itadmin/employees.html", users=users, supervisors=supervisors, stats=stats)

    @app.route("/it/cab-dashboard", methods=["GET"])
    @login_required
    @ensure_role("hr", "itadmin")
    def it_cab_dashboard():
        stats = _get_hr_stats()
        
        # Fetch all cab requests for the dashboard
        cab_requests = list(db.cab_requests.find().sort("date", DESCENDING))
        
        # Attach employee names
        for req in cab_requests:
            u = db.users.find_one({"id": req.get("employee_id")})
            if u:
                req["employee_name"] = u.get("name")
            else:
                req["employee_name"] = "Unknown"
        
        return render_template("itadmin/cab_dashboard.html", stats=stats, cab_requests=cab_requests)

    @app.route("/it/api/cab-stats", methods=["GET"])
    @login_required
    @ensure_role("hr", "itadmin")
    def it_api_cab_stats():
        # Get all cab requests
        cabs = list(db.cab_requests.find())
        
        # Prepare Monthly Stats (Level 0)
        monthly_stats = {}
        for c in cabs:
            # Assuming date format is YYYY-MM-DD
            try:
                dt = datetime.strptime(c.get("date", ""), "%Y-%m-%d")
                month_key = dt.strftime("%b %Y")
            except:
                month_key = "Unknown"
            
            if month_key not in monthly_stats:
                monthly_stats[month_key] = {"total": 0, "locations": {}}
            
            monthly_stats[month_key]["total"] += 1
            
            loc = c.get("destination", "Unknown")
            if loc not in monthly_stats[month_key]["locations"]:
                monthly_stats[month_key]["locations"][loc] = {"total": 0, "gender": {"Male": 0, "Female": 0}, "employees": []}
            
            # Fetch user for gender
            u = db.users.find_one({"id": c.get("employee_id")})
            gender = u.get("gender", "Male") if u else "Male"
            emp_name = u.get("name", "Unknown") if u else "Unknown"
            
            monthly_stats[month_key]["locations"][loc]["total"] += 1
            monthly_stats[month_key]["locations"][loc]["gender"][gender] += 1
            monthly_stats[month_key]["locations"][loc]["employees"].append({
                "id": c.get("employee_id"),
                "name": emp_name,
                "gender": gender,
                "origin": c.get("origin"),
                "destination": loc,
                "date": c.get("date"),
                "time": c.get("time"),
                "status": c.get("status")
            })

        # Summary Charts Data
        # Sort months for the trend chart
        sorted_months = sorted(monthly_stats.keys(), key=lambda x: datetime.strptime(x, "%b %Y"))
        summary = {
            "months": sorted_months,
            "requests": [monthly_stats[m]["total"] for m in sorted_months],
            "approvals": [len([e for l in monthly_stats[m]["locations"].values() for e in l["employees"] if e["status"] == "Approved"]) for m in sorted_months],
            "routes": {}
        }
        
        # Aggregate all routes across all months
        for m in monthly_stats:
            for loc, data in monthly_stats[m]["locations"].items():
                summary["routes"][loc] = summary["routes"].get(loc, 0) + data["total"]
            
        return {"monthly": monthly_stats, "summary": summary}

    @app.post("/it/employees/create")
    @login_required
    @ensure_role("itadmin")
    def it_create_employee():
        f = request.form
        emp_id = (f.get("id") or "").strip().lower()
        if not emp_id:
            flash("Employee ID is required.", "danger")
            return redirect(url_for("it_employees"))
        if app.db.users.find_one({"id": emp_id}):
            flash("Employee ID already exists.", "danger")
            return redirect(url_for("it_employees"))
        try:
            password = (f.get("password") or emp_id).strip()
            app.db.users.insert_one({
                "id": emp_id,
                "name": f.get("name"),
                "email": (f.get("email") or "").lower(),
                "role": f.get("role"),
                "department": f.get("department"),
                "designation": f.get("designation"),
                "supervisor": (f.get("supervisor") or "").strip().lower(),
                "phone": f.get("phone"),
                "nationality": f.get("nationality"),
                "gender": f.get("gender", "Male"),
                "emergency_contact": f.get("emergency_contact"),
                "joining_date": f.get("joining_date") or datetime.utcnow().strftime('%Y-%m-%d'),
                "last_reset_date": f.get("joining_date") or datetime.utcnow().strftime('%Y-%m-%d'),
                "leave_balance": int(f.get("leave_balance") or 14),
                "sick_leave_balance": int(f.get("sick_leave_balance") or 14),
                "password_hash": generate_password_hash(password)
            })
            
            flash(f"User {emp_id} created. Password: {password}", "success")
        except Exception as e:
            flash(f"Error creating user: {str(e)}", "danger")
        return redirect(url_for("it_employees"))

    @app.post("/it/employees/delete/<oid>")
    @login_required
    @ensure_role("itadmin")
    def it_delete_employee(oid):
        if session.get("user_id") == oid:
            flash("You cannot delete yourself.", "danger")
            return redirect(url_for("it_employees"))
        app.db.users.delete_one({"_id": ObjectId(oid)})
        flash("User deleted.", "success")
        return redirect(url_for("it_employees"))

    @app.post("/it/employees/edit/<oid>")
    @login_required
    @ensure_role("hr", "itadmin")
    def it_edit_employee(oid):
        f = request.form
        try:
            update = {
                "id": (f.get("id") or "").strip().lower(),
                "name": f.get("name"),
                "email": (f.get("email") or "").lower(),
                "role": f.get("role"),
                "department": f.get("department"),
                "designation": f.get("designation"),
                "supervisor": (f.get("supervisor") or "").strip().lower(),
                "phone": f.get("phone"),
                "nationality": f.get("nationality"),
                "gender": f.get("gender", "Male"),
                "joining_date": f.get("joining_date"),
                "emergency_contact": f.get("emergency_contact"),
                "leave_balance": int(f.get("leave_balance") or 0),
                "sick_leave_balance": int(f.get("sick_leave_balance") or 14)
            }
            if f.get("password"):
                update["password_hash"] = generate_password_hash(f.get("password"))
            app.db.users.update_one({"_id": ObjectId(oid)}, {"$set": update})
            flash("User updated.", "success")
        except Exception as e:
            flash(f"Error updating user: {str(e)}", "danger")
        return redirect(url_for("it_employees"))

    @app.post("/it/employees/bulk-upload")
    @login_required
    @ensure_role("itadmin")
    def it_bulk_upload_employees():
        import csv, io
        if 'file' not in request.files:
            flash("No file part", "danger")
            return redirect(url_for('it_employees'))
        
        file = request.files['file']
        if file.filename == '':
            flash("No selected file", "danger")
            return redirect(url_for('it_employees'))

        if not file.filename.endswith('.csv'):
            flash("Only CSV files are supported currently.", "danger")
            return redirect(url_for('it_employees'))

        try:
            stream = io.StringIO(file.stream.read().decode("UTF8"), newline=None)
            reader = csv.DictReader(stream)
            
            count = 0
            errors = []
            
            for row in reader:
                emp_id = str(row.get('id', '')).strip().lower()
                if not emp_id: continue
                
                if db.users.find_one({"id": emp_id}):
                    errors.append(f"User {emp_id} already exists.")
                    continue
                
                # Default password is the employee ID
                password = row.get('password') or emp_id
                
                user_doc = {
                    "id": emp_id,
                    "name": row.get('name'),
                    "email": (row.get('email') or "").lower(),
                    "role": row.get('role', 'employee'),
                    "department": row.get('department'),
                    "designation": row.get('designation'),
                    "supervisor": str(row.get('supervisor', '')).strip().lower(),
                    "phone": row.get('phone'),
                    "nationality": row.get('nationality'),
                    "gender": row.get('gender', 'Male'),
                    "joining_date": row.get('joining_date') or datetime.utcnow().strftime('%Y-%m-%d'),
                    "last_reset_date": datetime.utcnow().strftime('%Y-%m-%d'),
                    "leave_balance": int(row.get('leave_balance', 14)),
                    "sick_leave_balance": int(row.get('sick_leave_balance', 14)),
                    "password_hash": generate_password_hash(password)
                }
                db.users.insert_one(user_doc)
                count += 1
            
            if errors:
                flash(f"Uploaded {count} users. Skipped {len(errors)} duplicates.", "warning")
            else:
                flash(f"Successfully uploaded {count} users.", "success")
                
        except Exception as e:
            flash(f"Error processing file: {str(e)}", "danger")
            
        return redirect(url_for('it_employees'))

    @app.post("/it/requests/delete/<req_type>/<rid>")
    @login_required
    @ensure_role("itadmin")
    def it_delete_request(req_type, rid):
        coll_map = {
            "leave": "leave_requests",
            "visa": "visa_applications",
            "flight": "flight_requests",
            "cab": "cab_requests",
            "insurance": "insurance_applications",
            "resignation": "resignation_requests",
            "documents": "documents"
        }
        coll = coll_map.get(req_type)
        if not coll: abort(404)
        
        # Restoration logic for approved leaves
        if req_type == "leave":
            req = app.db[coll].find_one({"_id": ObjectId(rid)})
            if req and req.get("status") == "Approved":
                emp_id = req.get("employee_id")
                days = int(req.get("days") or 0)
                if emp_id and days > 0:
                    app.db.users.update_one({"id": emp_id}, {"$inc": {"leave_balance": days}})
                    logger.info(f"Restored {days} days to user {emp_id} due to request deletion")

        app.db[coll].delete_one({"_id": ObjectId(rid)})
        flash(f"{req_type.title()} request deleted.", "success")
        return redirect(request.referrer or url_for("dashboard"))

    # Document queues (HR)
    @app.get("/hr/documents/upload")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_documents_upload_page():
        docs = list(db.documents.find().sort("upload_date", ASCENDING))
        users = list(db.users.find({}, {"password_hash": 0}).sort("name", ASCENDING))
        stats = _get_hr_stats()
        return render_template("hr/upload_documents.html", docs=docs, users=users, stats=stats)

    @app.post("/hr/documents/upload_submit")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_documents_upload_submit():
        f = request.form
        employee_id = f.get("employee_id")
        dt_type = f.get("type")
        dt_name = f.get("name")
        dt_status = f.get("status", "Approved")
        file = request.files.get("file")
        
        # Validation: File Type and Size
        allowed_exts = {'pdf', 'png', 'jpg', 'jpeg'}
        ext = file.filename.rsplit('.', 1)[1].lower() if '.' in file.filename else ''
        if ext not in allowed_exts:
            flash("Invalid file type. Only PDF, PNG, JPG, JPEG are allowed.", "danger")
            return redirect(url_for("hr_documents_upload_page"))
            
        file.seek(0, 2) # Seek to end
        size = file.tell()
        file.seek(0) # Reset to beginning
        if size > 3 * 1024 * 1024:
            flash("File size exceeds 3MB limit.", "danger")
            return redirect(url_for("hr_documents_upload_page"))
        
        if not employee_id or not dt_name or not dt_type or not file or file.filename == "":
            flash("Employee, Document Name, Type, and File are required.", "danger")
            return redirect(url_for("hr_documents_upload_page"))
        
        target_user = db.users.find_one({"id": employee_id})
        if not target_user:
            flash("Invalid employee ID.", "danger")
            return redirect(url_for("hr_documents_upload_page"))

        # If status is Pending or SupervisorApproved, save to temp storage first
        if dt_status in ["Pending", "SupervisorApproved"]:
            try:
                file_name = f"{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{file.filename}"
                temp_path = get_temp_storage_path(file_name)
                file.save(temp_path)
                server_path = temp_path
            except Exception as e:
                flash(f"Error saving to temporary storage: {str(e)}", "danger")
                return redirect(url_for("hr_documents_upload_page"))
        else:
            # Direct save to permanent storage (HR Pre-approved)
            try:
                folder_path = get_employee_storage_path(target_user["id"], target_user["name"])
                os.makedirs(folder_path, exist_ok=True)
                
                file_name = file.filename
                file_path = os.path.join(folder_path, file_name)
                file.save(file_path)
                server_path = file_path
            except Exception as e:
                flash(f"Error saving file: {str(e)}", "danger")
                return redirect(url_for("hr_documents_upload_page"))
            
        db.documents.insert_one({
            "employee_id": employee_id,
            "name": dt_name,
            "type": dt_type,
            "doc_number": f.get("doc_number"),
            "nationality": f.get("nationality"),
            "passport_type": f.get("passport_type"),
            "visa_type": f.get("visa_type"),
            "country": f.get("country"),
            "issue_date": f.get("issue_date"),
            "expiry_date": f.get("expiry_date"),
            "upload_date": datetime.utcnow().strftime('%Y-%m-%d'),
            "status": dt_status,
            "file_name": file_name,
            "file_server_path": server_path,
            "created_at": datetime.utcnow()
        })
        flash("Document uploaded successfully.", "success")
        return redirect(url_for("hr_documents_upload_page"))

    @app.get("/hr/documents")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_documents():
        # HR sees all "Pending" documents directly
        docs = list(db.documents.find({"status": "Pending"}).sort("upload_date", ASCENDING))
        stats = _get_hr_stats()
        return render_template("hr/documents.html", docs=docs, stats=stats)

    @app.post("/hr/documents/<action>/<doc_id>")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_documents_action(action, doc_id):
        doc = db.documents.find_one({"_id": ObjectId(doc_id)})
        if not doc: abort(404)
        
        update = {"reviewed_by": session.get("id"), "review_date": datetime.utcnow().strftime('%Y-%m-%d')}
        
        if action == "approve": 
            update["status"] = "Approved"
            update["rejection_reason"] = ""
            # Move file from temp to permanent
            old_path = doc.get("file_server_path")
            if old_path and "temp" in old_path and os.path.exists(old_path):
                try:
                    target_user = db.users.find_one({"id": doc["employee_id"]})
                    if target_user:
                        folder_path = get_employee_storage_path(target_user["id"], target_user["name"])
                        os.makedirs(folder_path, exist_ok=True)
                        new_path = os.path.join(folder_path, doc['file_name'])
                        shutil.move(old_path, new_path)
                        update["file_server_path"] = new_path
                except Exception as e:
                    print(f"Error moving file: {e}")
                    flash(f"Approved but file move failed: {str(e)}", "warning")
                    
        elif action == "reject": 
            update["status"] = "Rejected"
            update["rejection_reason"] = request.form.get("rejection_reason", "")
            update["rejected_at"] = datetime.utcnow()
        else: 
            return redirect(url_for("hr_documents"))
        
        app.db.documents.update_one({"_id": ObjectId(doc_id)}, {"$set": update})
        flash("Document updated.", "success")
        return redirect(url_for("hr_documents"))

    def cleanup_rejected_docs():
        from datetime import timedelta
        cutoff = datetime.utcnow() - timedelta(days=2)
        rejected = list(db.documents.find({
            "status": "Rejected",
            "rejected_at": {"$lt": cutoff},
            "file_server_path": {"$ne": None}
        }))
        for r in rejected:
            path = r.get("file_server_path")
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                    db.documents.update_one({"_id": r["_id"]}, {"$set": {"file_server_path": None, "deleted_after_rejection": True}})
                except Exception as e:
                    print(f"Cleanup error for {path}: {e}")

    @app.get("/document/download/<doc_id>")
    @login_required
    def download_document(doc_id):
        doc = db.documents.find_one({"_id": ObjectId(doc_id)})
        if not doc: abort(404)
        
        # Security check: User can download their own docs, or HR/IT/Supervisor can download appropriate docs
        viewer_id = session.get("id")
        viewer_role = session.get("role")
        owner_id = doc.get("employee_id")
        
        is_owner = (viewer_id == owner_id)
        is_hr_it = (viewer_role in ["hr", "itadmin"])
        
        # Check if viewer is supervisor of owner
        is_supervisor = False
        if viewer_role == "supervisor":
            owner = db.users.find_one({"id": owner_id})
            if owner and owner.get("supervisor") == viewer_id:
                is_supervisor = True
                
        if not (is_owner or is_hr_it or is_supervisor):
            abort(403)
            
        path = doc.get("file_server_path")
        if not path or not os.path.exists(path):
            flash("File not found on storage server.", "danger")
            return redirect(request.referrer or url_for("dashboard"))
            
        return send_file(path, as_attachment=True, download_name=doc.get("file_name", "document"))

    @app.get("/document/view/<doc_id>")
    @login_required
    def view_document(doc_id):
        doc = db.documents.find_one({"_id": ObjectId(doc_id)})
        if not doc: abort(404)
        
        # Security check
        viewer_id = session.get("id")
        viewer_role = session.get("role")
        owner_id = doc.get("employee_id")
        
        is_owner = (viewer_id == owner_id)
        is_hr_it = (viewer_role in ["hr", "itadmin"])
        
        is_supervisor = False
        if viewer_role == "supervisor":
            owner = db.users.find_one({"id": owner_id})
            if owner and owner.get("supervisor") == viewer_id:
                is_supervisor = True
                
        if not (is_owner or is_hr_it or is_supervisor):
            abort(403)
            
        path = doc.get("file_server_path")
        if not path or not os.path.exists(path):
            flash("File not found on storage server.", "danger")
            return redirect(request.referrer or url_for("dashboard"))
            
        return send_file(path)

    # Approvals queues (HR)
    def _hr_queue(coll):
        return list(app.db[coll].find({"status":"SupervisorApproved"}).sort("created_at", ASCENDING))

    def _it_queue(coll):
        """IT Admin sees ALL requests regardless of status."""
        return list(app.db[coll].find({}).sort("created_at", DESCENDING))

    def _hr_history_queue(coll):
        return list(app.db[coll].find({"status": {"$in": ["Approved", "Rejected"]}}).sort("created_at", DESCENDING))

    # HR Document Approvals
    @app.get("/hr/document-approvals")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_document_approvals():
        # Clean Pending/History split for IT Admin/HR
        items = list(db.documents.find({"status":{"$in":["Pending","SupervisorApproved"]}}).sort("created_at", ASCENDING))
        history = list(db.documents.find({"status":{"$in":["Approved","Rejected"]}}).sort("created_at", DESCENDING))
        stats = _get_hr_stats()
        return render_template("hr/document_approvals.html", items=items, history=history, req_type="documents", stats=stats)

    # HR Leave Approvals
    @app.get("/hr/leave-approvals")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_leave_approvals():
        # Both IT Admin and HR see Pending/History split
        # Pending contains anything needing action
        leaves_raw = list(db.leave_requests.find({"status":{"$in":["Pending","SupervisorApproved"]}}).sort("start_date", ASCENDING))
        history_raw = list(db.leave_requests.find({"status":{"$in":["Approved","Rejected"]}}).sort("created_at", DESCENDING))
        
        # Attach employee info (name, balance) to each record
        def _attach_user_info(items):
            for item in items:
                u = db.users.find_one({"id": item.get("employee_id")})
                if u:
                    item["employee_name"] = u.get("name")
                    item["current_balance"] = u.get("leave_balance", 14)
            return items

        leaves = _attach_user_info(leaves_raw)
        history = _attach_user_info(history_raw)
        
        stats = _get_hr_stats()
        return render_template("hr/leave_approvals.html", leaves=leaves, history=history, stats=stats)

    @app.get("/hr/visa-approvals")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_visa_approvals():
        items = list(db.visa_applications.find({"status":{"$in":["Pending","SupervisorApproved"]}}).sort("created_at", ASCENDING))
        history = list(db.visa_applications.find({"status":{"$in":["Approved","Rejected"]}}).sort("created_at", DESCENDING))
        stats = _get_hr_stats()
        return render_template("hr/visa_approvals.html", items=items, history=history, req_type="visa", stats=stats)

    @app.get("/hr/flights")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_flights():
        name_filter = request.args.get("name", "").strip()
        flight_no_filter = request.args.get("flight_no", "").strip()
        status_filter = request.args.get("status", "").strip()
        
        query = {}
        if flight_no_filter: query["flight_no"] = {"$regex": flight_no_filter, "$options": "i"}
        if status_filter and status_filter != "All Statuses": query["status"] = status_filter
        
        if name_filter:
            uids = [u["id"] for u in db.users.find({"name": {"$regex": name_filter, "$options": "i"}}, {"id": 1})]
            query["employee_id"] = {"$in": uids}

        items = list(db.flights.find(query).sort("date", DESCENDING))
        users = {u["id"]: u for u in db.users.find({}, {"id":1,"name":1,"_id":0})}
        
        stats = _get_hr_stats()
        return render_template("hr/flights.html", items=items, users=users, stats=stats, filters={"name":name_filter, "flight_no":flight_no_filter, "status":status_filter})

    @app.post("/hr/flights/add")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_flights_add():
        import werkzeug.utils
        f = request.form
        ticket_file = request.files.get("ticket_file")
        ticket_file_path = ""
        
        if ticket_file and ticket_file.filename:
            filename = werkzeug.utils.secure_filename(ticket_file.filename)
            uniq_name = f"flight_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{filename}"
            upload_folder = os.path.join(app.root_path, "static", "uploads", "flights")
            os.makedirs(upload_folder, exist_ok=True)
            ticket_file.save(os.path.join(upload_folder, uniq_name))
            ticket_file_path = f"/static/uploads/flights/{uniq_name}"

        db.flights.insert_one({
            "employee_id": f.get("employee_id"),
            "flight_no": f.get("flight_no"),
            "destination": f.get("destination"),
            "date": f.get("date"),
            "time": f.get("time"),
            "airways": f.get("airways"),
            "ticket": f.get("ticket"),
            "ticket_file": ticket_file_path,
            "status": "Active",
            "created_at": datetime.utcnow()
        })
        flash("Flight added.", "success")
        return redirect(url_for("hr_flights"))

    @app.post("/hr/flights/update/<fid>")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_flights_update(fid):
        import werkzeug.utils
        f = request.form
        update_data = {
            "flight_no": f.get("flight_no"),
            "destination": f.get("destination"),
            "date": f.get("date"),
            "time": f.get("time"),
            "airways": f.get("airways"),
            "ticket": f.get("ticket"),
            "status": f.get("status") or "Active"
        }

        ticket_file = request.files.get("ticket_file")
        if ticket_file and ticket_file.filename:
            filename = werkzeug.utils.secure_filename(ticket_file.filename)
            uniq_name = f"flight_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{filename}"
            upload_folder = os.path.join(app.root_path, "static", "uploads", "flights")
            os.makedirs(upload_folder, exist_ok=True)
            ticket_file.save(os.path.join(upload_folder, uniq_name))
            update_data["ticket_file"] = f"/static/uploads/flights/{uniq_name}"

        app.db.flights.update_one({"_id": ObjectId(fid)}, {"$set": update_data})
        flash("Flight updated.", "success")
        return redirect(url_for("hr_flights"))

    @app.post("/hr/flights/delete/<fid>")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_flights_delete(fid):
        app.db.flights.delete_one({"_id": ObjectId(fid)})
        flash("Flight deleted.", "info")
        return redirect(url_for("hr_flights"))

    @app.get("/hr/insurance-approvals")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_insurance_approvals():
        items = list(db.insurance_applications.find({"status":{"$in":["Pending","SupervisorApproved"]}}).sort("created_at", ASCENDING))
        history = list(db.insurance_applications.find({"status":{"$in":["Approved","Rejected"]}}).sort("created_at", DESCENDING))
        stats = _get_hr_stats()
        return render_template("hr/insurance_approvals.html", items=items, history=history, req_type="insurance", stats=stats)

    @app.get("/hr/cab-approvals")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_cab_approvals():
        items_raw = list(db.cab_requests.find({"status":{"$in":["Pending","SupervisorApproved"]}}).sort("created_at", ASCENDING))
        history_raw = list(db.cab_requests.find({"status":{"$in":["Approved","Rejected"]}}).sort("created_at", DESCENDING))
        
        def _attach(items):
            for item in items:
                u = db.users.find_one({"id": item.get("employee_id")})
                if u:
                    item["employee_name"] = u.get("name")
            return items
            
        items = _attach(items_raw)
        history = _attach(history_raw)
        
        # Calculate driver occupancy based on approved requests
        approved_cabs = list(db.cab_requests.find({"status": "Approved"}))
        occupancy = {}
        for c in approved_cabs:
            d_date = c.get("date", "")
            d_time = c.get("time", "")
            d_name = c.get("driver_name", "")
            if d_date and d_time and d_name:
                key = f"{d_name}_{d_date}_{d_time}"
                occupancy[key] = occupancy.get(key, 0) + 1
        
        stats = _get_hr_stats()
        return render_template("hr/cab_approvals.html", items=items, history=history, req_type="cab", stats=stats, occupancy=occupancy)

    @app.get("/hr/resignation-approvals")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_resignation_approvals():
        items = list(db.resignation_requests.find({"status":{"$in":["Pending","SupervisorApproved"]}}).sort("created_at", ASCENDING))
        history = list(db.resignation_requests.find({"status":{"$in":["Approved","Rejected"]}}).sort("created_at", DESCENDING))
        stats = _get_hr_stats()
        return render_template("hr/resignation_approvals.html", items=items, history=history, req_type="resignation", stats=stats)

    @app.post("/hr/approve/<req_type>/<rid>")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_approve(req_type, rid):
        coll = {
            "leave":"leave_requests",
            "visa":"visa_applications",
            "flight":"flight_requests",
            "insurance":"insurance_applications",
            "cab":"cab_requests",
            "resignation":"resignation_requests",
            "documents":"documents"
        }.get(req_type)
        if not coll: abort(404)

        if req_type == "leave":
            req = app.db[coll].find_one({"_id": ObjectId(rid)})
            if req and req.get("status") != "Approved":
                emp_id = req.get("employee_id")
                days = int(req.get("days") or 0)
                l_type = req.get("type")
                if emp_id and days > 0:
                    u = db.users.find_one({"id": emp_id})
                    balances = _get_leave_balances(u)
                    if l_type == "Annual Leave" and balances["annual_available"] + days < days: # +days because it was already subtracted in _get_leave_balances via pending
                        # Actually, during approval, we just need to ensure the balance *was* available.
                        # Since we calculate on the fly, approving just changes the category from 'pending' to 'approved'.
                        pass
                    elif l_type == "Sick Leave" and balances["sick_available"] + days < days:
                        pass
                    # No manual deduction needed anymore!

        update_data = {"status": "Approved"}
        if req_type == "cab":
            driver_name = request.form.get("driver_name")
            driver_phone = request.form.get("driver_phone")
            if driver_name: update_data["driver_name"] = driver_name
            if driver_phone: update_data["driver_phone"] = driver_phone
        elif req_type == "resignation":
            new_date = request.form.get("new_date")
            if new_date:
                update_data["date"] = new_date
                # Recalculate duration_days based on selected date
                req = app.db[coll].find_one({"_id": ObjectId(rid)})
                if req:
                    start_dt = req.get("created_at") or datetime.utcnow()
                    try:
                        end_dt = datetime.strptime(new_date, '%Y-%m-%d')
                        diff = (end_dt - start_dt).days
                        update_data["duration_days"] = max(0, diff)
                    except: pass
        elif req_type == "documents":
            doc = app.db[coll].find_one({"_id": ObjectId(rid)})
            old_path = doc.get("file_server_path") if doc else None
            # Move file from temp to permanent
            if old_path and "temp" in old_path and os.path.exists(old_path):
                try:
                    target_user = db.users.find_one({"id": doc["employee_id"]})
                    if target_user:
                        folder_path = get_employee_storage_path(target_user["id"], target_user["name"])
                        os.makedirs(folder_path, exist_ok=True)
                        new_path = os.path.join(folder_path, doc['file_name'])
                        shutil.move(old_path, new_path)
                        update_data["file_server_path"] = new_path
                except Exception as e:
                    print(f"Error moving file: {e}")
                    flash(f"Approved but file move failed: {str(e)}", "warning")

        app.db[coll].update_one({"_id": ObjectId(rid)}, {"$set": update_data})
        flash("Approved.", "success")
        return redirect(request.referrer or url_for("hr_employees"))

    @app.post("/hr/reject/<req_type>/<rid>")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_reject(req_type, rid):
        coll = {
            "leave":"leave_requests",
            "visa":"visa_applications",
            "flight":"flight_requests",
            "insurance":"insurance_applications",
            "cab":"cab_requests",
            "resignation":"resignation_requests",
            "documents":"documents"
        }.get(req_type)
        if not coll: abort(404)
        rejection_reason = request.form.get("rejection_reason", "")
        update_data = {"status": "Rejected"}
        if rejection_reason:
            update_data["rejection_reason"] = rejection_reason
        app.db[coll].update_one({"_id": ObjectId(rid)}, {"$set": update_data})
        flash("Rejected.", "warning")
        return redirect(request.referrer or url_for("hr_employees"))

    @app.post("/hr/cancel/<req_type>/<rid>")
    @login_required
    def hr_cancel(req_type, rid):
        viewer_role = session.get("role")
        viewer_id = session.get("id")
        
        coll_name = {"leave":"leave_requests","visa":"visa_applications","flight":"flight_requests","insurance":"insurance_applications","cab":"cab_requests","resignation":"resignation_requests"}.get(req_type)
        if not coll_name: abort(404)
        
        req = app.db[coll_name].find_one({"_id": ObjectId(rid)})
        if not req: abort(404)
        
        # Authorization check
        target_emp = app.db.users.find_one({"id": req.get("employee_id")})
        is_hr_it = viewer_role in ["hr", "itadmin"]
        is_supervisor = (viewer_role == "supervisor" and target_emp and target_emp.get("supervisor") == viewer_id)
        
        if not (is_hr_it or is_supervisor):
            abort(403)
            
        # If it's a leave and was approved, reverse the balance
        if req_type == "leave" and req.get("status") == "Approved":
            emp_id = req.get("employee_id")
            days = int(req.get("days") or 0)
            if emp_id and days > 0:
                app.db.users.update_one({"id": emp_id}, {"$inc": {"leave_balance": days}})
                
        app.db[coll_name].update_one({"_id": ObjectId(rid)}, {"$set": {"status": "Cancelled"}})
        flash(f"{req_type.title()} request cancelled.", "info")
        return redirect(request.referrer or url_for("dashboard"))

    @app.get("/hr/visas")
    @login_required
    @ensure_role("hr","itadmin")
    def hr_visas():
        # Aggressive seeding for Visas
        if db.visas.count_documents({}) == 0:
            visa_seeds = [
                {"employee_id":"emp001","type":"Work Visa","country":"UAE","visa_number":"DXB-988221","issue_date":"2023-01-15","expiry_date":"2025-01-14","status":"Active","created_at":datetime.utcnow()},
                {"id":"emp002","employee_id":"it001","type":"Residence Permit","country":"USA","visa_number":"US-771190","issue_date":"2022-06-10","expiry_date":"2024-06-09","status":"Active","created_at":datetime.utcnow()},
                {"employee_id":"super001","type":"Business Visa","country":"UK","visa_number":"UK-LND-221","issue_date":"2023-03-05","expiry_date":"2024-03-04","status":"Active","created_at":datetime.utcnow()},
                {"employee_id":"hr001","type":"Work Visa","country":"India","visa_number":"IND-DL-883","issue_date":"2021-11-20","expiry_date":"2026-11-19","status":"Active","created_at":datetime.utcnow()}
            ]
            db.visas.insert_many(visa_seeds)
            logger.info("Visa records seeded.")

        # Filters
        name_filter = request.args.get("name", "").strip()
        country_filter = request.args.get("country", "").strip()
        status_filter = request.args.get("status", "").strip()
        
        query = {}
        if country_filter and country_filter != "All Countries": query["country"] = country_filter
        if status_filter and status_filter != "All Statuses": query["status"] = status_filter
        
        if name_filter:
            # Finding user IDs matching the name
            uids = [u["id"] for u in db.users.find({"name": {"$regex": name_filter, "$options": "i"}}, {"id": 1})]
            query["employee_id"] = {"$in": uids}

        items = list(db.visas.find(query).sort("employee_id", ASCENDING))
        users = {u["id"]: u for u in db.users.find({}, {"id":1,"name":1,"_id":0})}
        
        # Get unique countries for filter
        countries = sorted(list(set(v["country"] for v in db.visas.find({}, {"country": 1}))))
        
        stats = _get_hr_stats()
        return render_template("hr/visas.html", items=items, users=users, stats=stats, 
                               countries=countries, filters={"name":name_filter, "country":country_filter, "status":status_filter})

    @app.post("/hr/visas/add")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_visas_add():
        f = request.form
        emp_id = f.get("employee_id")
        issue = f.get("issue_date"); expiry = f.get("expiry_date")
        db.visas.insert_one({
            "employee_id": emp_id,
            "type": f.get("type"),
            "country": f.get("country"),
            "visa_number": f.get("visa_number"),
            "issue_date": issue,
            "expiry_date": expiry,
            "status": "Active",
            "created_at": datetime.utcnow()
        })
        flash("Visa added.", "success")
        return redirect(url_for("hr_visas"))

    @app.post("/hr/visas/update/<vid>")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_visas_update(vid):
        f = request.form
        app.db.visas.update_one({"_id": ObjectId(vid)}, {"$set":{
            "type": f.get("type"),
            "country": f.get("country"),
            "visa_number": f.get("visa_number"),
            "issue_date": f.get("issue_date"),
            "expiry_date": f.get("expiry_date"),
            "status": f.get("status") or "Active"
        }})
        flash("Visa updated.", "success")
        return redirect(url_for("hr_visas"))

    @app.post("/hr/visas/delete/<vid>")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_visas_delete(vid):
        app.db.visas.delete_one({"_id": ObjectId(vid)})
        flash("Visa deleted.", "warning")
        return redirect(url_for("hr_visas"))

    # Reports
    def _get_report_data(form_data):
        all_reqs = []
        for coll, rtype, date_field in [
            ("leave_requests","Leave","created_at"),
            ("visa_applications","Visa","created_at"),
            ("flight_requests","Flight","created_at"),
            ("insurance_applications","Insurance","created_at"),
            ("cab_requests","Cab","created_at"),
            ("resignation_requests","Resignation","created_at"),
        ]:
            for r in app.db[coll].find():
                all_reqs.append({
                    "employee_id": r.get("employee_id"),
                    "type": rtype,
                    "date": r.get("request_date") or r.get("application_date") or (r.get(date_field).strftime('%Y-%m-%d') if r.get(date_field) else ""),
                    "status": r.get("status")
                })
                
        dept = form_data.get("department")
        supervisor = form_data.get("supervisor")
        from_date = form_data.get("from_date")
        to_date = form_data.get("to_date")
        users = {u["id"]: u for u in app.db.users.find({}, {"password_hash": 0})}
        
        def ok(rec):
            u = users.get(rec["employee_id"]) or {}
            if dept and u.get("department") != dept: return False
            if supervisor and u.get("supervisor") != supervisor: return False
            if from_date and rec["date"] and rec["date"] < from_date: return False
            if to_date and rec["date"] and rec["date"] > to_date: return False
            return True
            
        rows = [r for r in all_reqs if ok(r)]
        for r in rows:
            u = users.get(r["employee_id"]) or {}
            r["emp_name"] = u.get("name") or r["employee_id"]
            r["department"] = u.get("department", "-")
            r["sup_id"] = u.get("supervisor")
            r["sup_name"] = users.get(r["sup_id"], {}).get("name", "-") if r["sup_id"] else "-"
            
        return rows, form_data

    @app.route("/hr/reports", methods=["GET", "POST"])
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_reports():
        users = list(db.users.find({}, {"password_hash": 0}))
        sups = [u for u in users if u.get("role") in ("supervisor","hr")]
        pending_hr = 0
        for coll in ["leave_requests", "visa_applications", "flight_requests", "cab_requests", "insurance_applications", "resignation_requests"]:
            pending_hr += db[coll].count_documents({"status":"SupervisorApproved"})
        pending_docs = db.documents.count_documents({"status":"SupervisorApproved"})
        stats = {
            "total_employees": db.users.count_documents({}),
            "pending_hr": pending_hr,
            "pending_docs": pending_docs
        }
        
        # Fetch unique departments for the dropdown
        depts = sorted(list(set(u.get("department") for u in users if u.get("department"))))
        
        report_data = None
        filters = {}
        if request.method == "POST":
            report_data, filters = _get_report_data(request.form)
            
        return render_template("hr/reports.html", supervisors=sups, departments=depts, stats=stats, report_data=report_data, filters=filters)

    @app.post("/hr/reports/export")
    @login_required
    @ensure_role("hr", "itadmin")
    def hr_reports_export():
        rows, _ = _get_report_data(request.form)
        # Build CSV using enriched fields already populated by _get_report_data
        lines = ["Employee ID,Employee Name,Department,Supervisor,Request Type,Request Date,Status"]
        for r in rows:
            emp_id = r.get("employee_id", "-")
            emp_name = r.get("emp_name", emp_id).replace(",", " ")
            dept = r.get("department", "-").replace(",", " ")
            sup = r.get("sup_name", "-").replace(",", " ")
            req_type = r.get("type", "-")
            date = r.get("date", "-")
            status = r.get("status", "-")
            lines.append(f"{emp_id},{emp_name},{dept},{sup},{req_type},{date},{status}")
        csv_content = "\n".join(lines)
        resp = make_response(csv_content)
        resp.headers['Content-Type'] = 'text/csv'
        resp.headers['Content-Disposition'] = 'attachment; filename=HRMS_Report.csv'
        return resp


    # Errors
    @app.errorhandler(Exception)
    def handle_exception(e):
        import traceback
        logger.error(f"500 Error: {e}\n{traceback.format_exc()}")
        return render_template("base.html", content="Internal Server Error"), 500

    @app.errorhandler(403)
    def e403(e): return render_template("base.html", content="Forbidden"), 403
    @app.errorhandler(404)
    def e404(e): return render_template("base.html", content="Not Found"), 404

    return app

if __name__ == "__main__":
    app = create_app()
    # Default to False (Production) for better performance on Windows Server
    debug_env = os.environ.get("FLASK_DEBUG", "False").lower() == "true"
    port = int(os.environ.get("FLASK_PORT", 5002))
    
    if debug_env:
        logger.info(f"HRMS Starting Flask development server on port {port}...")
        app.run(debug=True, port=port)
    else:
        from waitress import serve
        logger.info(f"HRMS Starting Waitress production server on port {port}...")
        serve(app, host='0.0.0.0', port=port, threads=8)

