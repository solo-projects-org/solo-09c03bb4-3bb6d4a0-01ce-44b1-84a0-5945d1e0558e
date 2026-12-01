"""财务档案金额单位校核 Web 应用。"""
import os

from flask import Flask

from . import db as db_module


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        ENTERPRISE=os.environ.get("FIN_ENTERPRISE", "示范企业有限公司"),
        CALIBER=os.environ.get("FIN_CALIBER", "企业会计准则"),
        DB_PATH=os.environ.get(
            "FIN_DB_PATH",
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "data", "finance.db"),
        ),
        DEMO=os.environ.get("FIN_DEMO", "1") == "1",
    )
    if config:
        app.config.update(config)
    app.secret_key = os.environ.get("FIN_SECRET", "dev-secret-change-me")

    db_module.init_app(app)

    from .web import bp
    app.register_blueprint(bp)
    return app
