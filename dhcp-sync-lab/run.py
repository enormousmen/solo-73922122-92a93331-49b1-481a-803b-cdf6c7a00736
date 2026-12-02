"""便捷启动入口：python run.py（开发用；容器内走 gunicorn）。"""

from app import create_app

if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=8000)
