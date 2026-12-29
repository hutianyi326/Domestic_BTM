# -*- coding: utf-8 -*-
"""API launcher: Windows 上必须在 uvicorn 之前设置 ProactorEventLoopPolicy
否则 asyncio.create_subprocess_exec 报 NotImplementedError"""
import sys, os, asyncio

if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import uvicorn

if __name__ == '__main__':
    port = int(os.environ.get('API_PORT', '18900'))
    host = os.environ.get('API_HOST', '127.0.0.1')
    config = uvicorn.Config('api.main:app', host=host, port=port, log_level='info')
    server = uvicorn.Server(config)
    if sys.platform == 'win32':
        # Keep the Proactor loop for the worker, including on newer Uvicorn.
        asyncio.run(server.serve())
    else:
        server.run()
