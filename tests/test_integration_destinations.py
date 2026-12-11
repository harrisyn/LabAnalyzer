"""An integration (plugin) versus a plain destination to the same platform."""

from labsync.config import add_destinations_for_setup, default_config, delivery_notes, new_destination


def paired(url="https://api.serenity.example/api/v2"):
    cfg = default_config()
    cfg["plugins"]["serenity"].update(enabled=True, url=url, device_key="sdk_test")
    return cfg


def rest(url):
    d = new_destination("http", "Old server")
    d["url"] = url
    return d


def test_setup_adds_results_and_images_destinations():
    cfg = paired()
    added = add_destinations_for_setup(cfg, "serenity")
    assert [d["type"] for d in cfg["destinations"]] == ["serenity"]
    assert [d["type"] for d in cfg["imaging"]["destinations"]] == ["serenity"]
    assert len(added) == 2
    assert delivery_notes(cfg) == []
    # Doing it again adds nothing
    assert add_destinations_for_setup(cfg, "serenity") == []
    assert len(cfg["destinations"]) == 1


def test_setup_keeps_an_existing_rest_destination_to_the_same_server():
    cfg = paired()
    cfg["destinations"].append(rest("https://API.serenity.example/api/v2/emr/lab-analyzer-results"))
    add_destinations_for_setup(cfg, "serenity")
    assert [d["type"] for d in cfg["destinations"]] == ["http"]
    assert delivery_notes(cfg) == []  # results do reach Serenity, once


def test_paired_without_a_results_destination_is_noted():
    notes = delivery_notes(paired())
    assert len(notes) == 1 and "no results go to it" in notes[0]


def test_not_paired_or_turned_off_gives_no_note():
    cfg = default_config()
    cfg["plugins"]["serenity"]["enabled"] = True  # on but no setup code yet
    assert delivery_notes(cfg) == []
    assert delivery_notes(default_config()) == []


def test_both_routes_to_the_same_server_are_noted():
    cfg = paired()
    cfg["destinations"] += [new_destination("serenity"), rest("https://api.serenity.example/api/v2/emr/x")]
    notes = delivery_notes(cfg)
    assert len(notes) == 1 and "twice" in notes[0]


def test_rest_to_another_server_or_turned_off_or_other_instruments_is_fine():
    cfg = paired()
    other = rest("https://lis.example.org/results")
    off = rest("https://api.serenity.example/x")
    off["enabled"] = False
    cfg["destinations"] += [new_destination("serenity"), other, off]
    assert delivery_notes(cfg) == []

    cfg = paired()
    a, b = new_destination("serenity"), rest("https://api.serenity.example/x")
    a["devices"], b["devices"] = ["dev-1"], ["dev-2"]
    cfg["destinations"] += [a, b]
    assert delivery_notes(cfg) == []
    b["devices"] = ["dev-2", "dev-1"]
    assert len(delivery_notes(cfg)) == 1
