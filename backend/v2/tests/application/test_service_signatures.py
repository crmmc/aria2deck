from __future__ import annotations

import importlib
import inspect

import pytest

TARGET_METHODS = [
    ("aria2deck.application.shares.access", "PublicShareService.browse"),
    ("aria2deck.application.downloads.follow", "TorrentFollowService.plan"),
    ("aria2deck.application.downloads.lifecycle", "FollowPort.plan"),
    ("aria2deck.application.downloads.rpc_projection", "global_stat_payload"),
    ("aria2deck.application.downloads.rpc_service", "_int_param"),
    ("aria2deck.application.downloads.rpc_service", "Aria2RpcService._tell_bucket"),
    ("aria2deck.application.downloads.ws_service", "WebSocketTaskService._pump"),
    ("aria2deck.application.packs.source_cleanup", "SourceCleanupWorker._remove_reference"),
    ("aria2deck.application.shares.access", "PublicShareService._download_group"),
    ("aria2deck.application.system.logs", "LogService._page"),
]


@pytest.mark.parametrize(("module_name", "qualname"), TARGET_METHODS)
def test_application_service_parameters_are_keyword_only(
    module_name: str, qualname: str
) -> None:
    target = importlib.import_module(module_name)
    for part in qualname.split("."):
        target = getattr(target, part)
    parameters = [
        parameter
        for parameter in inspect.signature(target).parameters.values()
        if parameter.name != "self"
    ]
    signature = inspect.Signature(parameters)

    signature.bind(**{parameter.name: None for parameter in parameters})
    with pytest.raises(TypeError):
        signature.bind(*([None] * len(parameters)))
    assert all(
        parameter.kind is inspect.Parameter.KEYWORD_ONLY for parameter in parameters
    )
