"""本地开发入口：python -m app 或 python run.py。

容器内使用 gunicorn 单 worker 运行（见 Dockerfile / docker-compose.yml），
保证内存中的仿真状态只有一份。
"""

from .routes import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=False)
