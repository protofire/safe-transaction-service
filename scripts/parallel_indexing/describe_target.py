"""
Print the database name of a run, then where it writes (PostgreSQL host and database,
Redis host and DB) without credentials, from DATABASE_URL and REDIS_URL.
"""

import os

import environ
from redis.connection import parse_url

db = environ.Env.db_url_config(os.environ["DATABASE_URL"])
pg_host = db.get("HOST") or db.get("OPTIONS", {}).get("host") or "localhost"
if db.get("PORT"):
    pg_host += f":{db['PORT']}"
redis = parse_url(os.environ["REDIS_URL"])
redis_host = redis.get("path") or f"{redis.get('host')}:{redis.get('port', 6379)}"
print(db["NAME"])
print(
    f"PostgreSQL {pg_host} database {db['NAME']}, "
    f"Redis {redis_host} DB {redis.get('db') or 0}"
)
