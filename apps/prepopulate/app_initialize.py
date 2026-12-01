import os
import re
import json
import click
import logging
import pymongo
import superdesk
import elasticsearch.exceptions

from pathlib import Path
from collections import OrderedDict

from superdesk.commands import cli
from superdesk.core import get_current_app, get_app_config
from superdesk.resource_fields import ETAG
from superdesk.commands.flush_elastic_index import FlushElasticIndex

logger = logging.getLogger(__name__)

"""
App initialization information, maps resource name to the file containing the data
and the index to be created for the resource and the boolean flag to update the
resource or not.
__entities__ = {
    "resource_name": ("file_name", "index_params", "do_patch")
}
"file_name" (str): name of the file containing seed data
"index_params list: List of key (field or List of tuple as required by pymongo create_index function.
http://api.mongodb.org/python/current/api/pymongo/collection.html
For example:
[[("first_name", pymongo.ASCENDING), ("last_name", pymongo.ASCENDING)], "username"] will create two indexes
- composite index of "first_name", "last_name" field.
- index on username field.
Alternatively index param can be specified as
[[("first_name", pymongo.ASCENDING), ("last_name", pymongo.ASCENDING)], [("username", pymongo.ASCENDING)]]
Options can be sent to index creation and in this case the last element in the list is the options
dictionary:
[[("first_name", pymongo.ASCENDING), ("last_name", pymongo.ASCENDING)], {'sparse': True}]
"""
__entities__ = OrderedDict(
    [
        (
            "roles",
            (
                "roles.json",
                [
                    [("name", pymongo.ASCENDING), {"unique": True, "background": True}],
                ],
                False,
            ),
        ),
        ("users", ("users.json", [], False)),
        ("stages", ("stages.json", ["desk"], False)),
        ("desks", ("desks.json", ["incoming_stage"], False)),
        ("vocabularies", ("vocabularies.json", "", True)),
        ("validators", ("validators.json", "", True)),
        (
            "content_templates",
            (
                "content_templates.json",
                [
                    [("template_name", pymongo.ASCENDING)],
                    [("next_run", pymongo.ASCENDING)],
                ],
                False,
            ),
        ),
        ("content_types", ("content_types.json", "", True)),
        ("config", ("config.json", "", True)),
        (
            "published",
            (
                None,
                [
                    [("expiry", pymongo.ASCENDING), ("_created", pymongo.ASCENDING), ("state", pymongo.ASCENDING)],
                    [("item_id", pymongo.ASCENDING), ("state", pymongo.ASCENDING)],
                    [("publish_sequence_no", pymongo.ASCENDING)],
                    [("queue_state", pymongo.ASCENDING)],
                ],
                False,
            ),
        ),
        (
            "activity",
            (
                None,
                [
                    [("_created", pymongo.DESCENDING), {"expireAfterSeconds": 86400}],
                    [
                        ("user", pymongo.ASCENDING),
                        ("_created", pymongo.DESCENDING),
                    ],
                    [("item", pymongo.ASCENDING), ("read", pymongo.ASCENDING), ("user", pymongo.ASCENDING)],
                    [("resource", pymongo.ASCENDING), ("data.provider_id", pymongo.ASCENDING)],
                ],
                False,
            ),
        ),
        (
            "archive",
            (
                None,
                [
                    [("_updated", pymongo.ASCENDING)],
                    [("expiry", pymongo.ASCENDING), ("state", pymongo.ASCENDING)],
                    [("type", pymongo.ASCENDING)],
                    [("groups.refs.residRef", pymongo.ASCENDING), {"sparse": True}],
                    [("schedule_settings.utc_publish_schedule", pymongo.ASCENDING), ("state", pymongo.ASCENDING)],
                    [("unique_name", pymongo.ASCENDING)],
                ],
                False,
            ),
        ),
        (
            "archive_versions",
            (None, [[("_id_document", pymongo.ASCENDING), ("_current_version", pymongo.ASCENDING)]], False),
        ),
        (
            "ingest",
            (
                None,
                [
                    [("expiry", pymongo.ASCENDING), ("ingest_provider", pymongo.ASCENDING)],
                    [("guid", pymongo.ASCENDING)],
                ],
                False,
            ),
        ),
        (
            "publish_queue",
            (
                None,
                [
                    [
                        ("_created", pymongo.DESCENDING),
                        ("state", pymongo.ASCENDING),
                        ("destination.delivery_type", pymongo.ASCENDING),
                    ],
                    [("item_id", pymongo.ASCENDING), ("item_version", pymongo.ASCENDING)],
                    [("state", pymongo.ASCENDING), ("destination.delivery_type", pymongo.ASCENDING)],
                    [("subscriber_id", pymongo.ASCENDING)],
                    [("_updated", pymongo.DESCENDING)],
                    [("ingest_provider", pymongo.ASCENDING)],
                ],
                False,
            ),
        ),
        (
            "archived",
            (
                None,
                [
                    [("archived_id", pymongo.ASCENDING), {"unique": True}],
                    [("item_id", pymongo.ASCENDING)],
                ],
                False,
            ),
        ),
        (
            "legal_archive",
            (
                None,
                [
                    [("versioncreated", pymongo.DESCENDING)],
                ],
                False,
            ),
        ),
        (
            "legal_archive_versions",
            (None, [[("_id_document", pymongo.ASCENDING), ("_current_version", pymongo.ASCENDING)]], False),
        ),
        ("legal_publish_queue", (None, [[("_updated", pymongo.DESCENDING)]], False)),
        ("dictionaries", ("dictionaries.json", "", True)),
        ("ingest_providers", ("ingest_providers.json", "", True)),
        ("search_providers", ("search_providers.json", "", True)),
        ("products", ("products.json", "", True)),
        ("subscribers", ("subscribers.json", "", True)),
        ("workspaces", ("workspaces.json", "", True)),
        ("item_comments", (None, [[("item", pymongo.ASCENDING), ("_created", pymongo.DESCENDING)]], True)),
        (
            "audit",
            (
                None,
                [[("_updated", pymongo.ASCENDING)], [("_id", pymongo.ASCENDING), ("_updated", pymongo.ASCENDING)]],
                False,
            ),
        ),
        ("contacts", ("contacts.json", "", False)),
        ("planning_types", ("planning_types.json", "", True)),
        ("planning_export_templates", ("planning_export_templates.json", "", True)),
        ("coverage_profiles", ("coverage_profiles.json", "", True)),
    ]
)
INIT_DATA_PATH = Path(__file__).resolve().parent / "data_init"


def get_filepath(filename, path=None):
    """Get filepath for filename.

    If path is set, only check that. Otherwise use configured INIT_DATA_PATH,
    and if the file is not there, check default data path in core.

    :param filename: filename
    :param path: custom path
    """
    if path:
        dirs = [path]
    else:
        dirs = [
            get_app_config("INIT_DATA_PATH", INIT_DATA_PATH),
            INIT_DATA_PATH,
        ]

    for basedir in dirs:
        filepath = Path(basedir) / filename
        if filepath.exists():
            return filepath


@cli.command("app:initialize_data")
@click.option("--entity-name", "-n", multiple=True, help="Entity(ies) to initialize")
@click.option("--full-path", "-p", help="Path of the file to import")
@click.option("--sample-data", is_flag=True, help="Use sample data")
@click.option("--force", "-f", is_flag=True, help="Update item even if modified by user")
@click.option("--init-index-only", "-i", is_flag=True, help="Initialize index only")
async def app_initialize_data_command(*args, **kwargs):
    """Initialize application with predefined data for various entities.

    Loads predefined data (vocabularies, desks, etc..) for instance.
    Mostly used for to load initial data for production instances,
    using **app:prepopulate** command in this case is bad practice,
    because it will load a lot of redundant data which is difficult to get rid of.

    Supported entities:
    ::

        roles, users, desks, stages, vocabularies, validators, content_templates,
        content_types, published, activity, archive, archive_versions, ingest,
        publish_queue, archived, legal_archive, legal_archive_versions, legal_publish_queue,
        dictionaries, ingest_providers, search_providers, products, subscribers,
        workspaces, item_comments, audit, contacts, planning_types

    If no --entity-name parameter is supplied, all the entities are inserted.

    The entities:
    ::

        vocabularies, validators, content_types, dictionaries, ingest_providers,
        search_providers, products, subscribers, workspaces, item_comments,
        planning_types

    will be updated with the predefined data if it already exists,
    no action will be taken for the other entities.

    Args:
        entity_name (str | list | None, optional): Entity(ies) to initialize.
        path (str | None, optional): Path of the file to import.
        sample_data (bool, optional): If True, sample data will be used.
        force (bool, optional): If True, update items even if they have been modified by the user.
        init_index_only (bool, optional): If True, only the indexes are initialized.

    Example:
    ::

        $ python manage.py app:initialize_data
        $ python manage.py app:initialize_data --entity-name=vocabularies
        $ python manage.py app:initialize_data --entity-name=content_types

    """
    return await app_initialize_data_handler(*args, **kwargs)


async def app_initialize_data_handler(
    entity_name=None, full_path=None, sample_data=False, force=False, init_index_only=False
):
    logger.info("Starting data initialization")
    logger.info("Config: %s", get_app_config("APP_ABSPATH"))

    # create indexes in mongo
    # We can safely ignore duplicate key errors as this only affects performance
    # As we want the rest of this command to still execute
    app = get_current_app()
    app.init_indexes(ignore_duplicate_keys=True)

    rebuild_elastic_on_init_data_error = get_app_config("REBUILD_ELASTIC_ON_INIT_DATA_ERROR")

    # put mapping to elastic
    try:
        await app.data.init_elastic(app, raise_on_mapping_error=rebuild_elastic_on_init_data_error)
    except elasticsearch.exceptions.TransportError as err:
        logger.error(err)
        if rebuild_elastic_on_init_data_error:
            logger.warning("Can't update the mapping, running app:flush_elastic_index command now.")
            await FlushElasticIndex().run(sd_index=True, capi_index=True)
        else:
            logger.warning("Can't update the mapping, please run app:flush_elastic_index command.")

    if init_index_only:
        logger.info("Only indexes initialized.")
        return 0

    path = full_path
    if sample_data:
        if not path:
            path = INIT_DATA_PATH.parent / "data_sample"
        else:
            raise ValueError("path and sample_data should not be set at the same time")

    if entity_name:
        if isinstance(entity_name, str):
            entity_name = [entity_name]
        for name in entity_name:
            (file_name, index_params, do_patch) = __entities__[name]
            await import_file(name, path, file_name, index_params, do_patch, force)
        return 0

    for name, (file_name, index_params, do_patch) in __entities__.items():
        try:
            await import_file(name, path, file_name, index_params, do_patch, force)
        except KeyError:
            continue
        except Exception as ex:
            logger.exception(ex)
            logger.info("Exception loading entity {} from {}".format(name, file_name))

    logger.info("Data import finished")
    return 0


async def import_file(entity_name, path, file_name, index_params, do_patch=False, force=False):
    """Imports seed data based on the entity_name (resource name) from the file_name specified.

    index_params use to create index for that entity/resource

    :param str entity_name: name of the resource
    :param str file_name: file name that contains seed data
    :param list index_params: list of indexes that is created on that entity.
    For example:
    [[("first_name", pymongo.ASCENDING), ("last_name", pymongo.ASCENDING)], "username"] will create two indexes
    - composite index of "first_name", "last_name" field.
    - index on username field.
    Alternatively index param can be specified as
    [[("first_name", pymongo.ASCENDING), ("last_name", pymongo.ASCENDING)], [("username", pymongo.ASCENDING)]]
    Refer to pymongo create_index documentation for more information.
    http://api.mongodb.org/python/current/api/pymongo/collection.html
    :param bool do_patch: if True then patch the document else don't patch.
    """
    logger.info("Process %r", entity_name)
    file_path = file_name and get_filepath(file_name, path)
    app = get_current_app()

    if not file_path:
        pass
    elif not file_path.exists():
        logger.info(" - file not exists: %s", file_path)
    else:
        logger.info(" - got file path: %s", file_path)
        with file_path.open("rt", encoding="utf-8") as app_prepopulation:
            service = superdesk.get_resource_service(entity_name)
            json_data = json.loads(app_prepopulation.read())
            data = [fillEnvironmentVariables(item) for item in json_data]
            deleted_ids = [item["_id"] for item in data if item and item.get("_deleted") and item.get("_id")]
            data = [item for item in data if item and not item.get("_deleted")]
            data = [app.data.mongo._mongotize(item, service.datasource) for item in data]

            if deleted_ids:
                delete_lookup = {"_id": {"$in": deleted_ids}}
                delete_lookup = app.data.mongo._mongotize(delete_lookup, service.datasource)

                if hasattr(service, "delete_async"):
                    deleted_result = await service.delete_async(delete_lookup)
                else:
                    deleted_result = service.delete(delete_lookup)

                deleted_id_set = set()
                for item in deleted_result or []:
                    if isinstance(item, dict) and "_id" in item:
                        deleted_id_set.add(str(item["_id"]))
                    else:
                        deleted_id_set.add(str(item))

                for deleted_id in deleted_ids:
                    if str(deleted_id) in deleted_id_set:
                        logger.info(" - deleted tombstone record: %s", deleted_id)
                    else:
                        logger.info(" - record marked for deletion already missing: %s", deleted_id)

            existing = service.get_from_mongo(None, {})
            existing_data = []
            update_data = True
            if not do_patch and existing.count() > 0:
                logger.info(" - data already exists none will be loaded")
                update_data = False
            elif do_patch and existing.count() > 0:
                logger.info(" - data already exists it will be updated")

            if update_data:
                if do_patch:
                    for item in existing:
                        for loaded_item in data:
                            if "_id" in loaded_item and loaded_item["_id"] == item["_id"]:
                                data.remove(loaded_item)
                                if force or item.get("init_version", 0) < loaded_item.get("init_version", 0):
                                    existing_data.append(loaded_item)

                if data:
                    for item in data:
                        if not item.get(ETAG):
                            item.setdefault(ETAG, "init")

                    if entity_name == "vocabularies":
                        # Create Vocabulary documents 1 at a time
                        # as some CVs use `link_vocab` and `link_field` to link CV items
                        # otherwise an exception would be thrown if it doesn't exist
                        for item in data:
                            # We know `vocabularies` service has `post_async`, so use it without checking
                            await service.post_async([item])
                    elif hasattr(service, "post_async"):
                        await service.post_async(data)
                    else:
                        service.post(data)

                if existing_data and do_patch:
                    for item in existing_data:
                        item["_etag"] = "init"
                        if hasattr(service, "update_async"):
                            await service.update_async(item["_id"], item, service.find_one(None, _id=item["_id"]))
                        else:
                            service.update(item["_id"], item, service.find_one(None, _id=item["_id"]))

            logger.info(" - file imported successfully: %s", file_name)

    if index_params:
        for index in index_params:
            crt_index = list(index) if isinstance(index, list) else index
            options = crt_index.pop() if isinstance(crt_index[-1], dict) and isinstance(index, list) else {}
            collection = app.data.mongo.pymongo(resource=entity_name).db[entity_name]
            options.setdefault("background", True)
            index_name = collection.create_index(crt_index, **options)
            logger.info(" - index: %s for collection %s created successfully.", index_name, entity_name)


def fillEnvironmentVariables(item):
    variables = {}
    text = json.dumps(item)

    for variable in re.findall('#ENV_([^#"]+)#', text):
        value = os.environ.get(variable, None)
        if not value:
            return None
        else:
            variables[variable] = value

    for name in variables:
        text = text.replace("#ENV_%s#" % name, variables[name])

    return json.loads(text)
