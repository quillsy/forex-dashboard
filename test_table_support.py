"""Observe table inputs while exercising the genuine presentation renderers."""
from unittest.mock import patch


def render_status_for_test(ui, *args, **kwargs):
    import live_data
    from dashboard_ui import render_table, render_overview

    def table(target, data, **options):
        target.table_inputs(data)
        return render_table(target, data, **options)

    def overview(target, data, *rest):
        target.table_inputs(data)
        return render_overview(target, data, *rest)

    with patch('dashboard_ui.render_table', side_effect=table), \
         patch('dashboard_ui.render_overview', side_effect=overview):
        return live_data.render_status(ui, *args, **kwargs)
