"""Run the mock cal.com API:  python -m mock_calcom  (http://localhost:8001)"""
import uvicorn

from .app import create_app

if __name__ == "__main__":
    uvicorn.run(create_app(), host="127.0.0.1", port=8001, log_level="warning")
