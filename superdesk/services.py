# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013, 2014 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

import random
import pymongo
import logging

from typing import Dict, Any, List, Optional, Union, Generator
from eve.utils import ParsedRequest
from eve.methods.common import resolve_document_etag

from quart_babel import gettext

from superdesk.resource_fields import ETAG
from superdesk.flask import g
from superdesk.errors import SuperdeskApiError
from superdesk.utc import utcnow
from superdesk.cache import cache


logger = logging.getLogger(__name__)


class BaseService:
    """
    Base service for all endpoints, defines the basic implementation for CRUD datalayer functionality.
    """

    datasource: Union[str, None]
    is_async = False

    def __init__(self, datasource: Optional[str] = None, backend=None):
        self.backend = backend
        self.datasource = datasource

    def init(self, datasource: str, backend=None):
        self.datasource = datasource
        self.backend = backend

    def on_create(self, docs):
        pass

    def on_created(self, docs):
        pass

    def on_update(self, updates, original):
        pass

    def on_updated(self, updates, original):
        pass

    def on_replace(self, document, original):
        pass

    def on_replaced(self, document, original):
        pass

    def on_delete(self, doc):
        pass

    def on_deleted(self, doc):
        pass

    def on_fetched(self, doc):
        pass

    def on_fetched_item(self, doc):
        pass

    def create(self, docs, **kwargs):
        ids = self.backend.create(self.datasource, docs, **kwargs)
        return ids

    def update(self, id, updates, original):
        return self.backend.update(self.datasource, id, updates, original)

    def system_update(self, id, updates, original, **kwargs):
        return self.backend.system_update(self.datasource, id, updates, original, **kwargs)

    def replace(self, id, document, original):
        res = self.backend.replace(self.datasource, id, document, original)
        return res

    def delete(self, lookup):
        res = self.backend.delete(self.datasource, lookup)
        return res

    def delete_ids_from_mongo(self, ids):
        res = self.backend.delete_ids_from_mongo(self.datasource, ids)
        return res

    def delete_from_mongo(self, lookup: Dict[str, Any]):
        """Delete items from mongo only

        .. versionadded:: 2.4.0

        .. warning:: ``on_delete`` and ``on_deleted`` is **NOT** called with this action

        :param dict lookup: User mongo query syntax
        :raises SuperdeskApiError.forbiddenError if search is enabled for this resource
        """

        self.backend.delete_from_mongo(self.datasource, lookup)

    def delete_docs(self, docs):
        for doc in docs:
            self.on_delete(doc)
        res = self.backend.delete_docs(self.datasource, docs)
        for doc in docs:
            self.on_deleted(doc)
        return res

    def find_one(self, req, **lookup):
        res = self.backend.find_one(self.datasource, req=req, **lookup)
        return res

    def find(self, where, **kwargs):
        """Find items in service collection using mongo query.

        :param dict where:
        """
        return self.backend.find(self.datasource, where, **kwargs)

    def get(self, req, lookup):
        if req is None:
            req = ParsedRequest()
        return self.backend.get(self.datasource, req=req, lookup=lookup)

    def get_from_mongo(self, req, lookup, projection=None):
        if req is None:
            req = ParsedRequest()
        if not req.projection and projection:
            from superdesk.core import json

            req.projection = json.dumps(projection)
        return self.backend.get_from_mongo(self.datasource, req=req, lookup=lookup)

    def get_all(self):
        return self.get_from_mongo(None, {}).sort("_id")

    def find_and_modify(self, query, update, **kwargs):
        return self.backend.find_and_modify(self.datasource, filter=query, update=update, **kwargs)

    def get_all_batch(self, size=500, max_iterations=10000, lookup: dict | None = None):
        """Gets all items using multiple queries.

        When processing big collection and doing something time consuming you might get
        a mongo cursor timeout, this should avoid it fetching `size` items in memory
        and closing the cursor in between.
        """
        last_id = None
        base_lookup = lookup or {}
        for i in range(max_iterations):
            _lookup = base_lookup.copy()
            if last_id is not None:
                # keep original lookup while paging by _id
                _lookup = {"$and": [_lookup, {"_id": {"$gt": last_id}}]} if _lookup else {"_id": {"$gt": last_id}}
            items = list(self.get_from_mongo(req=None, lookup=_lookup).sort("_id").limit(size))
            if not len(items):
                break
            for item in items:
                yield item
                last_id = item["_id"]
        else:
            logger.warning("Not enough iterations for resource %s", self.datasource)

    def get_all_batch_elastic(
        self,
        query: dict,
        size: int = 500,
        max_iterations: int = 10000,
    ) -> Generator[dict, None, None]:
        """Helper function to get all items from this resource, in batches

        The default arguments allow iterating over 5 million documents.
        If more is needed, then consider increasing ``size`` and/or ``max_iterations``

        .. note::
            If multiple documents share the same ``_created`` and ``_updated`` values,
            pagination can become inconsistent. If this is an issue, consider using a more
            stable unique tiebreaker (e.g. a combination of ``_created`` ``_updated`` and ``_id``).

        .. note::
            This helper uses ``search_after`` without an Elasticsearch point-in-time (PIT) or
            snapshot. As a result, if the underlying index is updated while iteration is in
            progress, documents may move between pages, be skipped, or be returned more than
            once. It should therefore only be relied upon against a quiescent index, or in
            contexts where such inconsistencies are acceptable.

        :param query: An Elasticsearch query used to filter items returned by this resource
        :param size: The number of items to fetch on each iteration
        :param max_iterations: Maximum number of iterations to run, before returning gracefully
        :return: A generator yielding a dictionary of documents
        """

        es_query = query.copy() if query else {}
        es_query["size"] = size
        if not es_query.get("sort"):
            raise SuperdeskApiError.badRequestError(
                gettext("Running `get_all_batch_elastic` without a sort is not supported")
            )

        for _ in range(max_iterations):
            cursor = self.backend.search_raw(self.datasource, es_query)
            if not cursor:
                logger.warning("No cursor returned for search", extra={"resource": self.datasource})
                break

            items_yielded = False
            for item in cursor:
                items_yielded = True
                yield item

            if not items_yielded:
                break

            try:
                last_hit = cursor.hits["hits"]["hits"][-1]
            except (KeyError, IndexError, TypeError):
                last_hit = None

            if not last_hit or not last_hit.get("sort"):
                logger.warning("No sort value found in es hit for resource", extra={"resource": self.datasource})
                break

            es_query["search_after"] = last_hit["sort"]
        else:
            logger.warning("Not enough iterations for resource", extra={"resource": self.datasource})

    def _validator(self, skip_validation=False):
        from superdesk.core import get_app_config, get_current_app

        resource_def = get_app_config("DOMAIN")[self.datasource]
        schema = resource_def["schema"]

        return (
            None
            if skip_validation
            else get_current_app().validator(
                schema, resource=self.datasource, allow_unknown=resource_def["allow_unknown"]
            )
        )

    def _resolve_defaults(self, doc):
        validator = self._validator()
        if validator:
            normalized = validator.normalized(doc, always_return_document=True)
            doc.update(normalized)
        return doc

    def post(self, docs, **kwargs):
        for doc in docs:
            self._resolve_defaults(doc)
        self.on_create(docs)
        ids = self.create(docs, **kwargs)
        self.on_created(docs)
        return ids

    def patch(self, id, updates):
        from superdesk.core import get_app_config

        original = self.find_one(req=None, _id=id)
        updated = original.copy()
        self.on_update(updates, original)
        updated.update(updates)
        if get_app_config("IF_MATCH"):
            resolve_document_etag(updated, self.datasource)
            updates[ETAG] = updated[ETAG]
        res = self.update(id, updates, original)
        self.on_updated(updates, original)
        return res

    def put(self, id, document):
        self._resolve_defaults(document)
        original = self.find_one(req=None, _id=id)
        self.on_replace(document, original)
        resolve_document_etag(document, self.datasource)
        res = self.replace(id, document, original)
        self.on_replaced(document, original)
        return res

    def delete_action(self, lookup=None):
        if lookup is None:
            lookup = {}
            docs = []
        else:
            docs = list(doc for doc in self.get_from_mongo(None, lookup).sort("_id", pymongo.ASCENDING))
        if not docs:
            return self.delete(lookup)
        return self.delete_docs(docs)

    async def is_authorized(self, **kwargs) -> bool:
        """Subclass should override if the resource handled by the service has intrinsic privileges.

        :param kwargs: should have properties which help in authorizing the request
        :return: ``False`` if unauthorized and True if authorized
        """
        return True

    def search(self, source):
        """Search using search backend.

        :param source: query source param
        """
        return self.backend.search(self.datasource, source)

    def remove_from_search(self, item):
        """Remove item from search.

        :param dict item: item
        """
        return self.backend.remove_from_search(self.datasource, item)

    def update_data_from_json(self, items):
        success = []
        for item in items:
            try:
                orig = self.find_one(req=None, _id=item["_id"])
                # update _created and _updated key if keys provided in json
                if item.get("_created"):
                    item["_created"] = orig["_created"] if orig else utcnow()
                if item.get("_updated"):
                    item["_updated"] = utcnow()

                res = self.post([item]) if not orig else self.patch(orig["_id"], item)
                if res:
                    success.append(res)
            except Exception as ex:
                raise SuperdeskApiError.badRequestError(
                    gettext("Uploaded file is invalid, Error occured:{}.").format(str(ex))
                )

        if success:
            return {
                "_status": "SUCCESS",
                "_success": {"code": 200, "_message": "{} uploaded successfully.".format(self.datasource)},
                "items": success,
            }

        return {
            "_status": "ERR",
            "_error": {"code": 400, "_message": "Unable to update {}.".format(self.datasource)},
            "items": items,
        }

    def count(self, lookup: dict | None = None) -> int:
        return self.backend.count(self.datasource, lookup)


class Service(BaseService):
    pass


class CacheableService(BaseService):
    """Handles caching for the resource, will invalidate on any changes to the resource."""

    uses_cache = True
    datasource: str
    cache_lookup = {}

    @property
    def cache_key(self) -> str:
        return "cached:{}".format(self.datasource)

    def get_cached(self) -> List[Dict[str, Any]]:
        @cache(
            ttl=3600 + random.randrange(1, 300),
            tags=(self.datasource,),
            key=lambda fn: f"_cache_mixin:{self.datasource}",
        )
        def _get_cached_from_db():
            return list(self.get_from_mongo(req=None, lookup=self.cache_lookup))

        if not hasattr(g, self.cache_key):
            setattr(g, self.cache_key, _get_cached_from_db())

        return getattr(g, self.cache_key)

    def get_cached_by_id(self, _id):
        cached = self.get_cached()
        for item in cached:
            if item.get("_id") == _id:
                return item
        logger.warning("Cound not find item in cache resource=%s id=%s", self.datasource, _id)
        return self.find_one(req=None, _id=_id)
