"""配置管理：环境变量加载与配置项定义。

使用 pydantic-settings BaseSettings，支持 .env 文件 + 环境变量覆盖。
字段命名严格对齐 .env.example，扁平结构（因 .env 为扁平命名）。
"""

from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url


class Settings(BaseSettings):
    """全局配置，从 .env 文件或环境变量加载。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ========== 数据库 ==========
    DATABASE_URL: str = "postgresql+psycopg_async://memlake:memlake@localhost:5432/memlake"
    DATABASE_POOL_SIZE: int = 10
    DATABASE_MAX_OVERFLOW: int = 20

    # ========== MCP 网关 ==========
    MCP_SERVER_NAME: str = "mem-lake"
    MCP_SERVER_HOST: str = "0.0.0.0"
    MCP_SERVER_PORT: int = 8000
    MCP_RATE_LIMIT_QPS: int = 100
    # 认证失败限流：按来源 IP 统计未携带 Key / 认证失败 / 认证 DB 异常，
    # 防止 bcrypt/DB 被打爆。成功认证的请求不计数；与 MCP_RATE_LIMIT_QPS
    #（按已认证 Key 的工具调用限流）相互独立。
    MCP_AUTH_RATE_LIMIT_QPS: int = 20
    MCP_PUBLIC_URL: str = "http://localhost:8000/mcp"

    # ========== Embedding 服务 ==========
    EMBEDDING_DIMENSION: int = 1024
    EMBEDDING_DEVICE: str = "cpu"
    EMBEDDING_HOST: str = "localhost"
    EMBEDDING_PORT: int = 8001

    # ========== 可视化控制台 ==========
    VISUAL_ENABLED: bool = False
    VISUAL_HOST: str = "0.0.0.0"
    VISUAL_PORT: int = 8090
    VISUAL_USERNAME: str = "memlake_view"
    # 无默认口令：VISUAL_ENABLED=true 时必须显式配置，否则拒绝启动
    VISUAL_PASSWORD: str = ""
    VISUAL_SESSION_SECRET: str = ""  # 空=每次进程启动随机生成（重启后需重新登录）
    VISUAL_GRAPH_MAX_NODES: int = 1000

    # ========== Rerank 精排 ==========
    # bge-reranker-base（CrossEncoder）路径。空字符串=不启用精排。
    # 留空时 ENABLE_RERANK 即使为 True 也不生效，检索退回 RRF 原序。
    RERANK_MODEL_PATH: str = ""
    # 精排候选数（取 RRF 融合后前 N 个精排），越小延迟越低。
    # 2026-11-12 实测（71 条 v2.19 需求自检索，hit@k）：30→10 时
    # hit@1 71.8%→76.1%、hit@5 95.8%→100%，端到端 4.0s→1.65s——
    # 长尾候选被 cross-encoder 提拔成噪声，收窄候选池质量反而更优
    RERANK_TOP_K: int = 10
    # 总开关：配合 RERANK_MODEL_PATH 非空才真正启用
    ENABLE_RERANK: bool = True

    # ========== AGE 图 ==========
    AGE_GRAPH_NAME: str = "mem_lake_graph"

    # ========== 安全 ==========
    BCRYPT_ROUNDS: int = 12
    APPROVAL_WARNING_DAYS: int = 7
    APPROVAL_TIMEOUT_DAYS: int = 30
    # 冲突检测相似度阈值。0.85 落在相关(≥0.912)/不相关(≤0.807)空隙内
    # （Qwen3-Embedding-0.6B query-doc 模式实测分布）。
    # 换 embedding 模型后须用 scripts/calibrate_conflict_threshold.py 重标。
    CONFLICT_SIMILARITY_THRESHOLD: float = 0.85

    # ========== 后台向量补全 ==========
    # 写入/审批后是否自动启动后台 embedding worker。测试环境可关闭，
    # 避免后台任务跨事件循环持有连接；生产默认开启。
    EMBED_ON_WRITE_ENABLED: bool = True

    # ========== 宽松模式（免审批直接入库）==========
    # 全局主开关：false 时即便某个 Access Key 标记为宽松（lax_mode=true）也强制走审批，
    # 作为紧急熔断（单一判定源见 approval/service.submit_batch_with_mode）。
    LAX_MODE_ENABLED: bool = True

    # ========== 业务阈值（可环境覆盖）==========
    # 单审批批次 items 上限（节点+边总数，防止一次灌入造成滥用）
    MAX_ITEMS_PER_BATCH: int = 50
    # 节点 title/content 等文本字段最大长度（字符，防御超长内容撑爆存储/嵌入）
    MAX_CONTENT_LENGTH: int = 10000
    # 标签语义扩展的相似度阈值（默认 0.7）：仅保留余弦相似度 >= 阈值的候选标签
    TAG_EXPANSION_THRESHOLD: float = 0.7
    # 冲突建议级别阈值：检索最高相似度 >= 该值 → manual_merge，否则 review
    CONFLICT_SUGGEST_PENDING: float = 0.95

    # ========== 可观测性 ==========
    # 是否挂载网关 /metrics（Prometheus 拉取）。面向内网，默认不加鉴权。
    OBS_METRICS_ENABLED: bool = True
    # 结构化日志格式：console（可读文本，默认）/ json（单行 JSON，生产）
    OBS_LOG_FORMAT: str = "console"

    def validate_runtime(self) -> None:
        """启动期校验关键安全/限流配置，避免拼写错误静默使用默认值。"""
        if not 1 <= self.MCP_RATE_LIMIT_QPS <= 10_000:
            raise ValueError(
                f"MCP_RATE_LIMIT_QPS 必须在 1..10000，当前 {self.MCP_RATE_LIMIT_QPS}"
            )
        if not 1 <= self.MCP_AUTH_RATE_LIMIT_QPS <= 10_000:
            raise ValueError(
                "MCP_AUTH_RATE_LIMIT_QPS 必须在 1..10000，"
                f"当前 {self.MCP_AUTH_RATE_LIMIT_QPS}"
            )
        if self.MAX_ITEMS_PER_BATCH < 1:
            raise ValueError("MAX_ITEMS_PER_BATCH 必须 >= 1")
        if self.MAX_CONTENT_LENGTH < 1:
            raise ValueError("MAX_CONTENT_LENGTH 必须 >= 1")
        try:
            make_url(self.DATABASE_URL)
        except Exception as exc:  # noqa: BLE001 - 统一转换为可操作配置错误
            raise ValueError(
                "DATABASE_URL 无法解析；请检查密码是否包含未转义的 @ : / ? # 等字符，"
                "或 URL 缺少驱动/主机/数据库名"
            ) from exc

    @model_validator(mode="after")  # type: ignore[untyped-decorator]
    def _require_visual_password(self) -> "Settings":
        """开启控制台时必须显式配置非空口令。

        历史上曾内置默认口令并随开源仓库公开，已按泄露处理；此处改为
        缺失即拒绝启动，避免任何部署沿用可预测口令。
        """
        if self.VISUAL_ENABLED and not self.VISUAL_PASSWORD.strip():
            raise ValueError(
                "VISUAL_ENABLED=true 时必须设置非空 VISUAL_PASSWORD（不再提供默认口令）"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """返回 Settings 单例（lru_cache 保证进程内复用）。"""
    return Settings()
