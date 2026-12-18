"""Shared report queries for callers with parsed arguments."""


def preflight(repo, adapter, config_path=None, model=None):
    from ..preflight import preflight as check

    return check(repo, adapter, config_path, model)


def models(config, *, refresh=False, include_all=False):
    from ..model_detect import models_report

    return models_report(config, refresh=refresh, include_all=include_all)


def route(repo, *, task, level, mode, controller, config_path=None, override=None, effort=None,
          card_effort=None, adapter=None, refresh=False, verbose=False):
    from ..catalog import CONTROLLER_FAMILIES
    from ..route import route as select_route, route_inputs

    options = {}
    if controller not in CONTROLLER_FAMILIES:
        options["_inputs"] = route_inputs(repo, config_path, controller)

    return select_route(
        repo, task=task, level=level, mode=mode, controller=controller, config_path=config_path,
        override=override, effort=effort, card_effort=card_effort, adapter=adapter,
        refresh=refresh, verbose=verbose, **options,
    )
