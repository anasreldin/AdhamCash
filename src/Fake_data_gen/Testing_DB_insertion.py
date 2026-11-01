import os
import random
import psycopg2
from dotenv import load_dotenv
from faker import Faker

load_dotenv()

dbname = os.getenv("PGDATABASE")
dbpass = os.getenv("PGPASSWORD")  # Refering to PGPASSword in my .env file 

NUM_ROWS = 30  # how many fake users to insert

fake = Faker('ar-EG')



def generate_user():
    STATUSES = ["active" , "closed", "active", "active" ,"suspended",  "active"]  # adjust to match your schema
    USER_TYPES = ["customer" ,"merchant", "customer", "customer"]  # adjust to match your schema
    user = (
        fake.random_element(USER_TYPES ),
        fake.name(),
        fake.unique.email(),  # unique avoids duplicate-email errors
        fake.random_element(STATUSES), 
        fake.date_time_between(start_date='-3M' , end_date='now')
    )
    return user 


rows = [generate_user() for _ in range(NUM_ROWS)]

# Connect to an existing database
conn = psycopg2.connect(dbname=dbname, user="postgres", password=dbpass)

try:
    with conn:  # commits on success, rolls back on error
        with conn.cursor() as cur:
            # %s placeholders let psycopg2 handle escaping safely
            cur.executemany(
                """
                INSERT INTO users (user_type, full_name, email, status, created_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                rows,
            ) 
finally:
    conn.close()
    

print("finshed")