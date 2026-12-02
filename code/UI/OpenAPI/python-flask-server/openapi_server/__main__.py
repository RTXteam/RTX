# ruff: noqa: E402
# pylint: disable=wrong-import-position
"""
Entry point for the ARAX TRAPI 2.0 web server.

This module initializes and launches the ARAX Translator Reasoner API service as a
FastAPI application served by uvicorn. It is intended to be executed via
`python -m openapi_server` in production environments.

Key responsibilities:
- Load runtime configuration from a local JSON config file.
- Optionally verify and update required ARAX databases.
- Optionally spawn and manage a background tasker process for asynchronous work.
- Configure signal handlers to reap child processes and clean up on shutdown.
- Build the FastAPI app (routers under /api/arax/v2.0, CORS, TRAPI-style 400/500 errors,
  this instance's own server URL in the served openapi.json) and start uvicorn on localhost.

Implementation notes:
- Uses `os.fork()` to launch the background tasker, and (in fork mode) /query and /response children.
- Dynamically modifies `sys.path` to import ARAX modules from the repository layout.
- OpenTelemetry tracing is currently disabled (see instrument()).

Configuration:
- The configuration file (`app_server_config.json`) resides alongside this module and may define:
    - `port` (int): TCP port the server listens on, on localhost (default: 5000)
    - `root_path` (str): public path prefix the proxy strips, e.g. "/beta" (default: "")
    - `check_databases` (bool): Whether to verify/update databases at startup (default: true)
    - `run_background_tasker` (bool): Whether to launch the background tasker (default: true)
    - `force_disable_telemetry` (bool): Override to disable OpenTelemetry (default: false)
    - `query_fork_mode` (bool): Run each /query and /response in a forked child (default: true)
    - `child_process_rlimit` (int): Virtual memory limit in bytes for forked /query children

Caveats:
- Relies on Unix-specific features (e.g., `os.fork()`); not compatible with Windows.
- Dynamic `sys.path` modification assumes a specific repository structure.

This module is primarily intended for deployment and operational use rather than reuse.
"""
import yaml
import warnings
warnings.filterwarnings(
    "ignore",
    message=r"Call to deprecated method __init__.*Jaeger.*",
    category=DeprecationWarning,
)
warnings.filterwarnings(
    "ignore",
    message=r"pkg_resources is deprecated as an API.*",
    category=UserWarning
)

import json
import os
import signal
import sys
import time
import traceback
from pathlib import Path
import setproctitle

from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.instrumentation.sqlite3 import SQLite3Instrumentor
from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
#from opentelemetry.exporter.jaeger.thrift import JaegerExporter
from opentelemetry.semconv.resource import ResourceAttributes
from opentelemetry.sdk.resources import Resource

def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


FLASK_DEFAULT_TCP_PORT = 5000

HERE = Path(__file__).resolve().parent

trapi_openapi_definition_cache = None
def trapi_openapi_definition():
    global trapi_openapi_definition_cache
    if trapi_openapi_definition_cache is None:
        yaml_filename = os.path.dirname(os.path.abspath(__file__)) + "/openapi/openapi.yaml"
        eprint(f"INFO: Reading OpenAPI definition {yaml_filename}")
        with open( yaml_filename, "r") as infile:
            trapi_openapi_definition_cache = yaml.safe_load(infile)
    return trapi_openapi_definition_cache


def add_to_syspath(path: Path) -> None:
    path_str = str(path.resolve())
    if path_str not in sys.path:
        sys.path.append(path_str)




def instrument(app, host, port):
    provider = TracerProvider(
        resource=Resource.create({
            ResourceAttributes.SERVICE_NAME: "ARAX"
        })
    )
    trace.set_tracer_provider(provider)
    provider.add_span_processor(
        SimpleSpanProcessor(
            JaegerExporter(
                agent_host_name=host,
                agent_port=port
            )
        )
    )

    #FlaskInstrumentor().instrument_app(app=app.app, tracer_provider=provider)
    #HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    #RequestsInstrumentor().instrument(tracer_provider=provider)
    #SQLite3Instrumentor().instrument(tracer_provider=provider)
    #AioHttpClientInstrumentor().instrument(tracer_provider=provider)


# How long to wait before restarting a crashed background tasker (issue 2908)
BACKGROUND_TASKER_FIRST_RESTART_DELAY_SEC = 30
BACKGROUND_TASKER_MAX_RESTART_DELAY_SEC = 900
BACKGROUND_TASKER_HEALTHY_RUN_SEC = 600


def run_background_tasker_with_restarts(parent_pid: int) -> None:
    """Run the background tasker in this child process and restart it after a crash.

    See ARAX issue 2908: when the tasker died, nothing started it again, the KP
    info caches stopped refreshing, and 24 hours later Expand refused every
    query. After a crash this waits 30 s, then 60 s, 120 s, ... up to 15 min
    before the next try. A run that lasted 10 min or more resets the wait.

    Only the first start does the one-time startup cleanup (ongoing query table,
    KP query cache), because on a restart the server may be running queries.

    This never returns: the tasker raises SystemExit when the parent server is
    gone, and this exits too if the server goes away while waiting to restart.
    The restart stays in this child, not in the parent, because the parent runs
    a threaded web server, and forking a threaded process can deadlock the child.
    """
    first_start = True
    restart_delay_sec = BACKGROUND_TASKER_FIRST_RESTART_DELAY_SEC
    while True:
        start_time = time.monotonic()
        try:
            from ARAX_background_tasker import ARAXBackgroundTasker  # pylint: disable=import-outside-toplevel, import-error
            ARAXBackgroundTasker(parent_pid, first_start=first_start).run_tasks()
            eprint("Background tasker run_tasks() returned unexpectedly")
        except Exception:  # pylint: disable=broad-exception-caught
            eprint("Error in ARAXBackgroundTasker.run_tasks()")
            eprint(traceback.format_exc())
        first_start = False
        if time.monotonic() - start_time >= BACKGROUND_TASKER_HEALTHY_RUN_SEC:
            restart_delay_sec = BACKGROUND_TASKER_FIRST_RESTART_DELAY_SEC
        eprint(f"{time.strftime('%Y-%m-%dT%H:%M:%S')}: ERROR: background tasker "
               f"stopped; restarting it in {restart_delay_sec} s")
        for _ in range(restart_delay_sec):
            if os.getppid() != parent_pid:
                eprint("Background tasker: parent server process is gone; exiting")
                os._exit(0)
            time.sleep(1)
        restart_delay_sec = min(restart_delay_sec * 2,
                                BACKGROUND_TASKER_MAX_RESTART_DELAY_SEC)


def main():
    rtx_root_dir = HERE / "../../../../.."
    add_to_syspath(rtx_root_dir / "code")
    from RTXConfiguration import RTXConfiguration  # pylint: disable=import-outside-toplevel, import-error
    rtx_config = RTXConfiguration()

    araxquery_dir = rtx_root_dir / "code/ARAX/ARAXQuery"
    add_to_syspath(araxquery_dir)

    code_dir = rtx_root_dir / "code/ARAX/ResponseCache"
    add_to_syspath(code_dir)

    code_dir = rtx_root_dir / "code/ARAX/KnowledgeSources"
    add_to_syspath(code_dir)

    # See ARAX issue 2788. Load kp_info_cacher once in the parent, before
    # the fork below and before any request threads start, so two threads
    # never import it for the first time at the same moment. Import the
    # bare name, not Expand.kp_info_cacher, because that is the sys.modules
    # key every runtime site uses and the one the race is on.
    add_to_syspath(araxquery_dir / "Expand")
    import kp_info_cacher  # noqa: F401  # pylint: disable=import-outside-toplevel, import-error, unused-import

    # See ARAX issue 2800. node_synonymizer builds its BMT toolkit lazily, so
    # build it here once in the single-threaded parent, before the fork below
    # and before any request threads start. Otherwise two request threads could
    # trigger the first build at the same moment. get_bmt_toolkit caches one
    # toolkit process-wide, so every controller reuses this one.
    nodesyn_dir = rtx_root_dir / "code/ARAX/NodeSynonymizer"
    add_to_syspath(nodesyn_dir)
    #try:
    #    import node_synonymizer  # pylint: disable=import-outside-toplevel, import-error
    #    node_synonymizer.get_bmt_toolkit()
    #except Exception as exc:  # pylint: disable=broad-exception-caught
    #    eprint("FATAL: NodeSynonymizer could not load the BMT toolkit at "
    #           f"startup, aborting. {exc}")
    #    sys.exit(1)

    config_file_path = HERE / "app_server_config.json"
    # Read any local configuration details for this instance
    local_config = {}
    try:
        with config_file_path.open('r', encoding="utf-8") as infile:
            local_config = json.load(infile)
        eprint(f"Loaded config file {config_file_path}")
    except FileNotFoundError:
        eprint("Using default config options because could not find "
               f"config file: {config_file_path}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON in config file: {config_file_path}: {exc}") from exc
    except OSError as exc:
        raise RuntimeError(f"Unable to read config file: {config_file_path}: {exc}") from exc
    tcp_port = local_config.get('port', FLASK_DEFAULT_TCP_PORT)
    root_path = local_config.get('root_path', '')
    check_databases = local_config.get('check_databases', True)
    run_background_tasker = local_config.get('run_background_tasker', True)
    force_disable_telemetry = local_config.get('force_disable_telemetry', False)
    query_fork_mode = local_config.get('query_fork_mode', True)
    eprint(f"Query fork mode: {query_fork_mode}")
    child_process_rlimit = local_config.get('child_process_rlimit', 34359738368)

    if check_databases:
        from ARAX_database_manager import ARAXDatabaseManager  # pylint: disable=import-outside-toplevel, import-error
        dbmanager = ARAXDatabaseManager(allow_downloads=True)
        try:
            eprint("Checking for complete databases")
            # check_versions returns True if new databases need to be downloaded
            if dbmanager.check_versions():
                # Every devarea on this host can link to the central databases, whatever its maturity (/ runs at staging)
                if rtx_config.domain == "arax.ncats.io":
                    eprint("ARAX databases incomplete; checking if only a symlink is missing")
                    dbmanager.symlink_from_central_and_write_versions(debug=True)
                else:
                    eprint("ARAX databases incomplete; unable to fix on this system; aborting application server startup")
                    sys.exit(1)
            eprint("ARAX databases are complete; proceeding with application start-up")
        except Exception:  # pylint: disable=broad-exception-caught
            eprint(traceback.format_exc())
            raise
        del dbmanager

    if run_background_tasker:
        parent_pid = os.getpid()
        pid = os.fork()
        if pid == 0:  # I am the child process
            sys.stdout = open(os.devnull, 'w', encoding="utf-8")  # pylint: disable=consider-using-with
            sys.stdin = open(os.devnull, 'r', encoding="utf-8")  # pylint: disable=consider-using-with
            setproctitle.setproctitle("python3 ARAX_background_tasker"
                                      f"::run_tasks [port={tcp_port}]")
            eprint("Starting background tasker in a child process")
            run_background_tasker_with_restarts(parent_pid)
            os._exit(1)
        elif pid > 0:  # I am the parent process
            child_pid = pid

            def receive_sigterm(signal_number, _):
                if signal_number == signal.SIGTERM:
                    if parent_pid == os.getpid():
                        try:
                            os.kill(child_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            eprint(f"child process {child_pid} is already gone; "
                                   "exiting now")
                        sys.exit(0)
                    else:
                        # handle exit gracefully in the child process
                        os._exit(0)

            signal.signal(signal.SIGTERM, receive_sigterm)
            eprint(f"Started the ARAX background tasker in child process {child_pid}")

        else:
            eprint("[__main__]: fork() unsuccessful")
            assert False, "****** fork() unsuccessful in __main__"

    # Reap finished child processes (forked /query, /response and /asyncquery children, and the
    # background tasker) on every server, not only when the tasker runs, so none are left as zombies
    def receive_sigchld(signal_number, _):
        if signal_number == signal.SIGCHLD:
            while True:
                try:
                    reaped_pid, _ = os.waitpid(-1, os.WNOHANG)
                    if reaped_pid == 0:
                        break
                except ChildProcessError as e:
                    eprint(f"{e!r}; this is expected if there are "
                           "no more child processes to reap")
                    break

    def receive_sigpipe(signal_number, _):
        if signal_number == signal.SIGPIPE:
            eprint("pipe error")
    signal.signal(signal.SIGCHLD, receive_sigchld)
    signal.signal(signal.SIGPIPE, receive_sigpipe)

    # loading overly general nodes JSON file
    #from Filter_KG.remove_nodes import RemoveNodes  # pylint: disable=import-outside-toplevel, import-error
    #RemoveNodes.load_block_list_file()

    from fastapi import FastAPI, APIRouter
    from fastapi.middleware.cors import CORSMiddleware
    import uvicorn # pylint: disable=import-outside-toplevel

    #from openapi_server.apis.pubmed_mesh_ngd_api import router as PubmedMeshNgdApiRouter
    from openapi_server.apis.asyncquery_api import router as AsyncqueryApiRouter
    from openapi_server.apis.asyncquery_status_api import router as AsyncqueryStatusApiRouter
    from openapi_server.apis.entity_api import router as EntityApiRouter
    #from openapi_server.apis.example_questions_api import router as ExampleQuestionsApiRouter
    from openapi_server.apis.meta_knowledge_graph_api import router as MetaKnowledgeGraphApiRouter
    from openapi_server.apis.query_api import router as QueryApiRouter
    from openapi_server.apis.response_api import router as ResponseApiRouter
    from openapi_server.apis.status_api import router as StatusApiRouter
    #from openapi_server.apis.translate_api import router as TranslateApiRouter

    # In FastAPI, custom JSON encoding is typically handled by creating a custom 
    # Response class (e.g., inheriting from starlette.responses.JSONResponse)
    # from openapi_server.provider import CustomJSONResponse 
    app = FastAPI(
        root_path=root_path,
        root_path_in_servers=False,  # served_openapi_definition() sets servers itself
        docs_url="/api/arax/v2.0/docs",
        openapi_url="/api/arax/v2.0/openapi.json"
        )

    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    from fastapi.encoders import jsonable_encoder

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(request, exc):
        # TRAPI specifies HTTP 400 (not FastAPI's default 422) for requests that don't match the schema
        errors = [{k: v for k, v in error.items() if k != "input"} for error in exc.errors()]
        return JSONResponse(status_code=400, media_type="application/problem+json",
                            content={"type": "about:blank", "title": "Bad Request", "status": 400,
                                     "detail": jsonable_encoder(errors)})

    def served_openapi_definition():
        spec = trapi_openapi_definition()
        # Point Swagger's "Try it out" at this instance, not a hard-coded host
        spec["servers"] = [{"url": f"{root_path}/api/arax/v2.0", "description": "This ARAX instance"}]
        return spec
    app.openapi = served_openapi_definition
    api_router = APIRouter(prefix="/api/arax/v2.0")
    app.include_router(api_router)

    api_prefix = "/api/arax/v2.0"
    #app.include_router(PubmedMeshNgdApiRouter, prefix=api_prefix)
    app.include_router(AsyncqueryApiRouter, prefix=api_prefix)
    app.include_router(AsyncqueryStatusApiRouter, prefix=api_prefix)
    app.include_router(EntityApiRouter, prefix=api_prefix)
    #app.include_router(ExampleQuestionsApiRouter, prefix=api_prefix)
    app.include_router(MetaKnowledgeGraphApiRouter, prefix=api_prefix)
    app.include_router(QueryApiRouter, prefix=api_prefix)
    app.include_router(ResponseApiRouter, prefix=api_prefix)
    app.include_router(StatusApiRouter, prefix=api_prefix)
    #app.include_router(TranslateApiRouter, prefix=api_prefix)

    # Record each request's client address for the query tracker's per-client limit
    from openapi_server.request_context import record_remote_address  # pylint: disable=import-outside-toplevel
    app.middleware("http")(record_remote_address)

    # Turn uncaught exceptions into a problem+json 500 here, inside the CORS middleware added below, so the
    # error response still carries CORS headers (Starlette's own 500 handler sits outside all middleware)
    async def uncaught_exception_to_500(request, call_next):
        try:
            return await call_next(request)
        except Exception as error:  # pylint: disable=broad-exception-caught
            eprint(f"ERROR: uncaught exception handling {request.method} {request.url.path}: "
                   f"{traceback.format_exc()}")
            return JSONResponse(status_code=500, media_type="application/problem+json",
                                content={"type": "about:blank", "title": "Internal Server Error", "status": 500,
                                         "detail": f"{type(error).__name__}: {error}"})
    app.middleware("http")(uncaught_exception_to_500)

# Store configuration in app.state
    app.state.QUERY_FORK_MODE = query_fork_mode
    app.state.CHILD_PROCESS_RLIMIT = child_process_rlimit

    # Set up CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    setproctitle.setproctitle(setproctitle.getproctitle() +
                              f" [port={tcp_port}]")
    if rtx_config.telemetry_enabled and not force_disable_telemetry:
        eprint("NOT Starting OpenTelemetry instrumentation")
        #instrument(app, rtx_config.jaeger_endpoint, rtx_config.jaeger_port)


    eprint(f"Starting ARAX API on TCP port: {tcp_port}")
    # /asyncquery forks the job from inside this process, and the child inherits the sockets of
    # Apache's keep-alive connections. With uvicorn's default 5s keep-alive timeout the parent
    # closes an idle connection while the child still holds it open, so Apache reuses a dead
    # connection and gets a 502 when the child exits. Keep idle connections open well past
    # Apache's backend keep-alive, as the old Werkzeug server did (it never timed them out).
    # Listen on localhost only (as Flask did): Apache in front proxies to this port, and binding all
    # interfaces would let clients bypass Apache and spoof the X-Forwarded-For header it sets
    uvicorn.run(app, host="127.0.0.1", port=tcp_port, timeout_keep_alive=300)


if __name__ == '__main__':
    main()
