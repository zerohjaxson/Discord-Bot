import threading
import time
import bot
from server import app, socketio

def start_web():
    socketio.run(app, host="0.0.0.0", port=5000,
                 use_reloader=False, allow_unsafe_werkzeug=True)

def start_bot():
    delay = 10
    while True:
        try:
            bot.run_bot()
        except Exception as e:
            print(f"[bot] crashed: {e}. Retrying in {delay}s...")
            time.sleep(delay)
            delay = min(delay * 2, 120)  # exponential backoff, cap at 2 min

if __name__ == "__main__":
    web_thread = threading.Thread(target=start_web, daemon=True)
    web_thread.start()
    start_bot()  # run in main thread with retry loop (keeps process alive)
