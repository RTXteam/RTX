# coding: utf-8

import json
import os
import setproctitle
import signal
import sys
import traceback
from typing import Union
from typing import TextIO, Any

from typing import ClassVar, Dict, List, Tuple  # noqa: F401

from pydantic import Field, StrictStr
from typing import Any, Dict
from typing_extensions import Annotated
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from openapi_server.models.response import Response
from openapi_server.apis.response_api_base import BaseResponseApi

from response_cache import ResponseCache
from openapi_server.request_context import get_app

def eprint(*args, **kwargs): print(*args, file=sys.stderr, **kwargs)

def _fork_mode() -> bool:
    """Fetch responses in a forked child (keeps large responses out of the server's memory) when the
    server's query_fork_mode setting is on, the same setting /query follows"""
    app = get_app()
    return getattr(app.state, "QUERY_FORK_MODE", True) if app is not None else True


class ImplResponseApi(BaseResponseApi):

    def __init__(cls, **kwargs):
        pass


    def child_receive_sigpipe(self, signal_number, frame):
        if signal_number == signal.SIGPIPE:
            eprint("[response_controller]: child process detected a "
                "SIGPIPE; exiting python")
            os._exit(0)


    def _get_response(self, response_id: str) -> Union[dict[str, Any], tuple[Any, ...]]:
        response_cache = ResponseCache()
        return response_cache.get_response(response_id)


    def get_response_in_child_process(self, response_id: str) -> TextIO:
        eprint("[response_controller]: Creating pipe and "
            "forking a child to get the response")
        read_fd, write_fd = os.pipe()

        # If there is any output in the buffer for either of those streams, when os.fork
        # is called, there will be two copies of the buffer, both pointing to the same
        # output stream, with the attendant potential for a double-write to the output
        # stream. So, ensure that both stderr and stdout are flushed before the fork.
        sys.stderr.flush()
        sys.stdout.flush()
        pid = os.fork()
        if pid == 0:  # I am the child process
            sys.stdout = open('/dev/null', 'w')
            sys.stdin = open('/dev/null', 'r')
            # child doesn't read from the pipe, it writes to it
            os.close(read_fd)
            setproctitle.setproctitle("python3 response_controller"
                                    "::get_response_in_child_process")
            # get rid of signal handler so we don't double-print to the log on
            # SIGPIPE error
            signal.signal(signal.SIGPIPE, self.child_receive_sigpipe)
            # disregard any SIGCHLD signal in the child process
            signal.signal(signal.SIGCHLD, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            try:
                # child process needs to get a stream object for the file
                # descriptor `write_fd`
                with os.fdopen(write_fd, 'w') as write_fo:
                    envelope = self._get_response(response_id)
                    write_fo.write(json.dumps(envelope))
                    write_fo.flush()

            # The reason why I am catching BaseException in the child process is because I
            # want to ensure that under no circumstances does the child process's cpython
            # exit with sys.exit; I only want it to exit with sys._exit, so no resource
            # (that I might have missed) that is jointly owned by child process and parent
            # process will be closed by the child process. The assumption that if such
            # resources exist, they are owned by the parent process and not to be touched by
            # the child process:
            except BaseException as e:
                eprint("Exception in response_controller.get_response_in_child_process: "
                    f"{type(e)}\n{traceback.format_exc()}")
                os._exit(1)
            os._exit(0)
        elif pid > 0:  # I am the parent process
            # the parent does not write to the pipe, it reads from it
            os.close(write_fd)
            eprint(f"[response_controller]: child process pid={pid}")
            read_fo = os.fdopen(read_fd, 'r')
        else:
            eprint("[response_controller]: fork() unsuccessful")
            assert False, "********** fork() unsuccessful; " +\
                "something went very wrong *********"
        return read_fo


    async def get_response(
        self,
        response_id: Annotated[StrictStr, Field(description="Identifier of the response to return")],
    ) -> Response:
        # Run blocking work in a worker thread so it doesn't stall the event loop
        resp_obj = await run_in_threadpool(self._fetch_response, response_id)
        if isinstance(resp_obj, tuple) and len(resp_obj) == 2:
            body, status_code = resp_obj
            return JSONResponse(content=body, status_code=status_code,
                                media_type="application/problem+json")
        return resp_obj


    def _fetch_response(self, response_id: str):
        if _fork_mode():
            read_fo = self.get_response_in_child_process(response_id)
            with read_fo:
                content = read_fo.read()
            if not content:
                # The child failed before writing anything (its traceback is in the server log)
                return ({"status": 500, "title": "Response retrieval failed", "type": "about:blank",
                         "detail": f"An error occurred while retrieving response_id={response_id}"}, 500)
            resp_obj = json.loads(content)
            if type(resp_obj) is list and len(resp_obj) == 2:
                resp_obj = tuple(resp_obj)
        else:
            resp_obj = self._get_response(response_id)
        return resp_obj


    async def post_response(
        self,
        body: Annotated[Dict[str, Any], Field(description="Object that provides annotation information")],
    ) -> object:
        # Run blocking work (database connection, file write) in a worker thread
        await run_in_threadpool(lambda: ResponseCache().store_callback(body))
        return 'received!'

