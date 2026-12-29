# -*- coding: utf-8; -*-
# This file is part of Superdesk.
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license
#
# Author  : Brian Mwangi
# Creation: 2026-12-16 18:00

from motor.motor_asyncio import AsyncIOMotorCollection, AsyncIOMotorDatabase

from superdesk.commands.data_updates import BaseDataUpdate


class DataUpdate(BaseDataUpdate):
    """Entries written before ``kind`` and ``item_type`` existed were all action runs on articles"""

    resource = "ai_events"
    use_async_resources: bool = True

    async def forwards(self, collection: AsyncIOMotorCollection, database: AsyncIOMotorDatabase):
        await collection.update_many({"kind": {"$exists": False}}, {"$set": {"kind": "action_run"}})
        await collection.update_many({"item_type": {"$exists": False}}, {"$set": {"item_type": "archive"}})

    async def backwards(self, collection: AsyncIOMotorCollection, database: AsyncIOMotorDatabase):
        raise NotImplementedError()
