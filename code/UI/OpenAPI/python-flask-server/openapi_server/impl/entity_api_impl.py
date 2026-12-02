# coding: utf-8

import sys

from typing import ClassVar, Dict, List, Tuple  # noqa: F401

from pydantic import Field, StrictStr
from typing import Any, Dict, List
from typing_extensions import Annotated
from starlette.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from openapi_server.models.entity_query import EntityQuery

from openapi_server.apis.entity_api_base import BaseEntityApi

from node_synonymizer import NodeSynonymizer

def eprint(*args, **kwargs): print(*args, file=sys.stderr, **kwargs)


def _bad_request(detail: str) -> JSONResponse:
    return JSONResponse(status_code=400, media_type="application/problem+json",
                        content={"type": "about:blank", "title": "Bad Request", "status": 400, "detail": detail})


class ImplEntityApi(BaseEntityApi):

    async def get_entity(
        self,
        q: Annotated[List[StrictStr], Field(description="A string to search by (name, abbreviation, CURIE, etc.). The parameter may be repeated for multiple search strings.")],
    ) -> object:
        if not q:
            return _bad_request("Required query parameter q is missing")
        # Run blocking work in a worker thread so it doesn't stall the event loop
        return await run_in_threadpool(self._get_normalizer_results, q)


    async def post_entity(
        self,
        body: Annotated[Dict[str, Any], Field(description="List of terms to get information about")],
    ) -> object:
        if body is None:
            return _bad_request("A request body with the terms to look up is required")
        # Run blocking work in a worker thread so it doesn't stall the event loop
        return await run_in_threadpool(self._get_normalizer_results, body.to_dict())


    def _get_normalizer_results(self, terms):
        synonymizer = NodeSynonymizer()
        return synonymizer.get_normalizer_results(terms)

