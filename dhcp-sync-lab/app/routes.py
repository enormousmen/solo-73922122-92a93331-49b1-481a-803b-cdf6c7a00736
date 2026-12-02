"""Flask 路由：演练页面 + JSON API。"""

from __future__ import annotations

from flask import Flask, jsonify, render_template, request

from .sim import SERVERS, DhcpSimulation


def create_app() -> Flask:
    app = Flask(__name__)
    sim = DhcpSimulation()
    app.config["SIM"] = sim

    @app.get("/")
    def index():
        return render_template("index.html", servers=SERVERS)

    @app.get("/api/state")
    def get_state():
        return jsonify(sim.snapshot())

    @app.post("/api/lease/request")
    def request_lease():
        data = request.get_json(silent=True) or request.form
        result = sim.request_lease(
            str(data.get("server", "")), str(data.get("client", ""))
        )
        return jsonify(result), (200 if result.get("ok") else 409)

    @app.post("/api/lease/renew")
    def renew_lease():
        data = request.get_json(silent=True) or request.form
        result = sim.renew_lease(
            str(data.get("server", "")), str(data.get("lease_id", ""))
        )
        return jsonify(result), (200 if result.get("ok") else 409)

    @app.post("/api/lease/release")
    def release_lease():
        data = request.get_json(silent=True) or request.form
        result = sim.release_lease(
            str(data.get("server", "")), str(data.get("lease_id", ""))
        )
        return jsonify(result), (200 if result.get("ok") else 409)

    @app.post("/api/link")
    def set_link():
        data = request.get_json(silent=True) or request.form
        connected = str(data.get("connected", "")).lower() in ("true", "1", "yes")
        return jsonify(sim.set_link(connected))

    @app.post("/api/clock")
    def advance_clock():
        data = request.get_json(silent=True) or request.form
        result = sim.advance_clock(data.get("seconds", 0))
        return jsonify(result), (200 if result.get("ok") else 400)

    @app.post("/api/reset")
    def reset():
        return jsonify(sim.reset())

    return app
