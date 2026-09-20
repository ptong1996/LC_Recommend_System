"""HTTP API 层 - 暴露推荐、知识图谱、用户/产品查询接口.

不导入 server, 避免循环依赖. 直接用法:
    from api import create_app
    app = create_app()
"""
