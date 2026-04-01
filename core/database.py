import mysql.connector.pooling
import os
import traceback
from dotenv import load_dotenv

# DYNAMIC PATH: Finds the root folder (one level up from 'core')
CORE_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(CORE_DIR)
load_dotenv(os.path.join(BASE_DIR, ".env"))

class DatabaseManager:
    def __init__(self):
        self.pool = None
        try:
            # Algorithm: Synchronous pooling to preserve existing core logic
            db_config = {
                "host": os.getenv("DB_HOST"),
                "user": os.getenv("DB_USER"),
                "password": os.getenv("DB_PASSWORD"),
                "pool_name": "nexus_pool",
                "pool_size": 25, # Slightly increased for parallel AI requests
                "autocommit": True
            }
            self.pool = mysql.connector.pooling.MySQLConnectionPool(**db_config)
            print(f"[INFO] Database Pool initialized for user: {os.getenv('DB_USER')}")
        except Exception as e:
            print(f"[CRITICAL] Database Pool failed: {e}")
            traceback.print_exc()

    def get_connection(self, db_name):
        """Acquires connection and switches DB context (secureapp vs college_db)."""
        if not self.pool:
            return None
        try:
            conn = self.pool.get_connection()
            cursor = conn.cursor()
            # Context Switch Logic
            cursor.execute(f"USE {db_name}")
            cursor.close()
            return conn
        except Exception as e:
            print(f"[ERROR] Failed to switch context to {db_name}: {e}")
            return None

# Global instance
db_manager = DatabaseManager()

def get_db(db_name):
    """The standard helper used across all core files."""
    return db_manager.get_connection(db_name)