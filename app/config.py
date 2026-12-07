"""运行期配置，均可通过环境变量覆盖。"""
import os

# SQLite 数据库文件路径（容器内挂载卷保持持久化）
DB_PATH = os.environ.get("ELEVATION_DB", "/data/elevation.db")

# 单次领图/查订正允许的最大格数，防止超大矩形拖垮服务
MAX_CELLS = int(os.environ.get("MAX_CELLS", "10000"))
