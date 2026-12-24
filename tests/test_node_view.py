"""The formatted Details page of a Node: cluster text is shown as text, never as markup."""
from klotse.ui import node_view

LINK = "<a href='https://example.com'>click</a>"


def test_cluster_values_are_escaped():
    html = node_view.render({"metadata": {"name": "n1"},
                             "spec": {"taints": [{"key": "k", "value": "<b>x</b>", "effect": "NoSchedule"}]},
                             "status": {"conditions": [{"type": "Ready", "status": "False", "message": LINK}]}})
    assert "<a href" not in html and "&lt;a href" in html
    assert "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;" in html
    assert "&lt;none&gt;" in html  # a node without roles
