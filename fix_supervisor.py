from pymongo import MongoClient
import os
from dotenv import load_dotenv

load_dotenv()
uri = os.getenv('MONGODB_URI')
client = MongoClient(uri)
db = client['hrms_v20']
res = db.users.update_one({'id': 'emp001'}, {'$set': {'supervisor': 'super001'}})
if res.modified_count > 0:
    print("Successfully updated emp001 supervisor to super001")
else:
    print("No changes made. Check if emp001 exists.")
