import os
from app import create_app
from app.services.seed import seed_demo_data
from config import get_config_class

app = create_app(get_config_class())

if __name__ == "__main__":
    with app.app_context():
        if (
            app.config.get("DEMO_MODE")
            and os.environ.get("MEDIVAULT_AUTO_SEED", "false").lower() == "true"
        ):
            seed_demo_data()
    port = int(os.environ.get("PORT", 5050))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port, debug=False)
