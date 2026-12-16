from .clean_images import cli_clean_images  # noqa
from .rebuild_elastic_index import cli_rebuild_elastic_index  # noqa
from .index_from_mongo import cli_index_from_mongo  # noqa
from .run_macro import run_macro  # noqa
from .data_updates import *  # noqa
from .delete_archived_document import *  # noqa
from .update_archived_document import *  # noqa
from .remove_exported_files import RemoveExportedFiles, cli_storage_remove_exported  # noqa
from .flush_elastic_index import FlushElasticIndex  # noqa
from .generate_vocabularies import cli_generate_vocabularies  # noqa
from . import data_manipulation  # noqa
from . import testing_restore  # noqa
from . import schema  # noqa
from .get_module_schema import get_module_schema  # noqa
from .async_cli import cli, commands_blueprint  # noqa
import superdesk


from superdesk.celery_app import celery


@celery.task()
def temp_file_expiry():
    RemoveExportedFiles().run()


def init_app(app) -> None:
    if app.config.get("SUPERDESK_TESTING", False):
        endpoint_name = "restore_record"
        service = testing_restore.ReusingRestoreRecordService(endpoint_name, backend=superdesk.get_backend())
        data_manipulation.RestoreRecordResource(endpoint_name, app=app, service=service)

        superdesk.intrinsic_privilege(resource_name=endpoint_name, method=["POST"])


def configure_cli(app) -> None:
    """
    Sets the current app instance into the `AsyncAppGroup` to later be passed as context of the commands.
    It also registers the commands blueprint
    """

    app.register_blueprint(commands_blueprint)
