from pymongo import MongoClient
import os
from dotenv import load_dotenv

load_dotenv()
uri = os.getenv('MONGODB_URI')
if not uri:
    # If .env is not in the current dir, try parent
    load_dotenv('../.env')
    uri = os.getenv('MONGODB_URI')

if not uri:
    print("MONGODB_URI not found")
    exit(1)

client = MongoClient(uri)
db = client['hrms_v20']
user = db.users.find_one({'id': 'emp001'})
if user:
    print(f"User: {user.get('name')} (ID: {user.get('id')})")
    print(f"Supervisor Field: '{user.get('supervisor')}'")
else:
    print("User emp001 not found")
