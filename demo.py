"""Print a simulated 30-day result for a demo plumbing business.

    python demo.py

For the clickable demo, run the server (uvicorn app.main:app) and open
http://localhost:8000, or use the live Vercel deployment.
Numbers are simulated. Never present them as real client results.
"""
from app import simulate

if __name__ == "__main__":
    m = simulate.month("https://reviews.example.com")
    print(f"{m['name']} - simulated 30 days")
    for k, v in m["stats"].items():
        print(f"  {k}: {v}")
