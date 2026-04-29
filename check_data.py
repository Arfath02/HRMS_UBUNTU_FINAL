from pymongo import MongoClient
import os
from dotenv import load_dotenv

load_dotenv()
client = MongoClient(os.environ.get("MONGODB_URI", "mongodb://localhost:27017"))
db = client[os.environ.get("MONGO_DB_NAME", "hrms_v20")]

print(f"Total cab requests: {db.cab_requests.count_documents({})}")
sample = db.cab_requests.find_one()
if sample:
    print("Sample request:")
    for k, v in sample.items():
        print(f"  {k}: {v}")
else:
    print("No cab requests found in database.")

print("\nStatus counts:")
statuses = db.cab_requests.aggregate([
    {"$group": {"_id": "$status", "count": {"$sum": 1}}}
])
for s in statuses:
    print(f"  {s['_id']}: {s['count']}")

print("\nDate formats:")
dates = db.cab_requests.aggregate([
    {"$group": {"_id": {"$substr": ["$date", 0, 10]}, "count": {"$sum": 1}}}
])
for d in dates:
    print(f"  {d['_id']}: {d['count']}")
