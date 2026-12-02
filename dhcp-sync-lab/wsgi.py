"""gunicorn 入口：app 为 create_app() 生成的 Flask 实例。"""

from app import create_app

app = create_app()
