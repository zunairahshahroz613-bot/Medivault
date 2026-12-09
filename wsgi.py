from app import create_app
from config import get_config_class

app = create_app(get_config_class())
