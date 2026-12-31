"""Read-only MCP tools. No document hydration or indexing at startup."""
import os
from pathlib import Path
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .catalog import Catalog
from .store import Store


INSTRUCTIONS = """销售五组公司产品知识库。先 get_sales5_coverage 查看覆盖与失败状态，再 search_sales5_products 或 search_sales5_applications，最后 read_sales5_source 核验上下文。回答必须附来源路径和页码/单元格/幻灯片/行号。仅登记文件、目录候选、已解析证据及逐项核验产品卡是不同状态。OCR是机器识别候选证据，型号、数字、单位和上下标须对照原页核验；converted document定位指向转换副本，不能声称原件页码。不要把目录名称当成已确认用途，不编造参数或应用；对旧报价、型号/版本冲突、配置与测试条件明确标记。compare_sales5_products 仅比较有据字段，未知保持未知。所有工具只读本地索引；耗时更新通过项目 update 命令单独执行。"""


def build_server(db_path: Path, *, portable=False, **mcp_settings):
    store = Store(db_path, read_only=True)
    catalog = Catalog(store)
    mcp = FastMCP("Sales Five Product Knowledge", instructions=INSTRUCTIONS, **mcp_settings)
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    def response(value):
        if portable:
            from .remote import portable_metadata
            return portable_metadata(value)
        return value

    @mcp.tool(annotations=read_only)
    def get_sales5_coverage() -> dict:
        """查询销售五组产品资料覆盖、解析状态和失败记录；回答产品问题前先调用。"""
        result = store.coverage()
        result.update(catalog.coverage())
        result["directory_candidate_groups"] = len(catalog.candidates())
        return response(result)

    @mcp.tool(annotations=read_only)
    def search_sales5_products(query: str, category: str | None = None, brand: str | None = None,
                               document_type: str | None = None, limit: int = 8, offset: int = 0) -> dict:
        """按中英文型号、品牌或产品关键词检索，有页码证据；返回已核验产品卡及目录候选。document_type: datasheet/manual/application/quotation/customer/software/paper/unclassified。"""
        return response(catalog.search(query, category, brand, document_type, limit, max(0, offset)))

    @mcp.tool(annotations=read_only)
    def get_sales5_product(product_id: str) -> dict:
        """读取搜索结果中指定产品ID的详情、规格、应用、限制及附件。目录候选保持待核验标记。"""
        return response(catalog.product(product_id))

    @mcp.tool(annotations=read_only)
    def search_sales5_applications(query: str, category: str | None = None, brand: str | None = None,
                                   limit: int = 8, offset: int = 0) -> dict:
        """按客户任务、行业或研究方向查相关产品、应用案例和原文证据；匹配不能替代适用条件核验。"""
        return response(catalog.search(query, category, brand, None, limit, max(0, offset), applications=True))

    @mcp.tool(annotations=read_only)
    def compare_sales5_products(product_ids: list[str], fields: list[str] | None = None) -> dict:
        """对比2至5个产品ID的有据参数；fields为字段名称，缺失或目录候选的参数返回未知。"""
        return response(catalog.compare(product_ids, fields))

    @mcp.tool(annotations=read_only)
    def read_sales5_source(source_id: str, locator: str | None = None, offset: int = 0, limit: int = 5) -> dict:
        """读取已登记来源的正文上下文。使用搜索返回的source_id和locator；offset/limit按证据块分页。"""
        return response(store.read_source(source_id, locator, offset, limit))

    return mcp


def run(db_path, transport="stdio", host=None, port=None):
    if transport == "stdio":
        build_server(Path(db_path)).run(transport="stdio")
        return
    if transport != "streamable-http":
        raise ValueError("Unsupported MCP transport")
    from .remote import build_http_app
    import uvicorn
    app = build_http_app(Path(db_path))
    host = host if host is not None else os.environ.get("SALES5_HOST", "127.0.0.1")
    port = int(port if port is not None else os.environ.get("SALES5_PORT", "8000"))
    if not host or not 1 <= port <= 65535:
        raise ValueError("HTTP host must be nonempty and port must be between 1 and 65535")
    uvicorn.run(app, host=host, port=port, proxy_headers=False, access_log=False, ws="none")
