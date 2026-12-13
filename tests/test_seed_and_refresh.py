import copy

from eds_rag.embeddings import HashingEmbedder
from eds_rag.introspect import load_snapshot, save_snapshot
from eds_rag.models import Column, TableDoc
from eds_rag.refresh import diff_docs
from eds_rag.seed import Seed, merge
from eds_rag.store import SchemaStore

from .conftest import fake_schema


def test_seed_only_mode_builds_annotated_docs():
    res = merge([], Seed.load())
    names = {d.full_name for d in res.docs}
    assert {"dbo.CrossRefs", "dbo.Requisitions", "domain.procurement"} <= names
    cr = next(d for d in res.docs if d.full_name == "dbo.CrossRefs")
    assert cr.source == "seed" and cr.row_count == 150_000_000
    assert any(not fk.declared for fk in cr.foreign_keys)
    assert res.stale_annotations == []


def test_merge_keeps_declared_fks_and_flags_stale_annotations():
    res = merge(fake_schema(), Seed.load())
    cr = next(d for d in res.docs if d.full_name == "dbo.CrossRefs")
    # VendorId/ItemId are declared; CatalogId only comes from the seed.
    assert [(f.column, f.declared) for f in cr.foreign_keys] == [
        ("VendorId", True), ("ItemId", True), ("CatalogId", False)
    ]
    assert cr.description.startswith("Vendor-item mapping")
    stale = "\n".join(res.stale_annotations)
    # Seed tables that aren't in the fake schema are reported, not invented.
    assert "dbo.BidHeaderDetail" in stale
    # Users table doesn't exist in the fake schema either.
    assert "dbo.Users" in stale


def test_merge_drops_expected_join_on_missing_column():
    schema = fake_schema()
    bh = next(d for d in schema if d.full_name == "dbo.Awards")
    bh.columns = [c for c in bh.columns if c.name != "VendorId"]
    bh.foreign_keys = [f for f in bh.foreign_keys if f.column != "VendorId"]
    res = merge(schema, Seed.load())
    assert any("dbo.Awards: expected_joins column 'VendorId'" in s for s in res.stale_annotations)


def test_snapshot_roundtrip(tmp_path):
    docs = fake_schema()
    save_snapshot(docs, tmp_path / "snap.json")
    loaded = load_snapshot(tmp_path / "snap.json")
    assert [d.structure_signature() for d in loaded] == [d.structure_signature() for d in docs]


def test_diff_detects_drift():
    old = merge(fake_schema(), Seed.load()).docs
    new_raw = copy.deepcopy(fake_schema())
    vendors = next(d for d in new_raw if d.full_name == "dbo.Vendors")
    vendors.columns.append(Column("DateModified", "datetime"))
    vendors.columns = [c for c in vendors.columns if c.name != "Active"]
    vendors.columns.append(Column("IsActive", "bit", nullable=False))
    po = next(d for d in new_raw if d.full_name == "dbo.PO")
    po.columns[3] = Column("Total", "decimal(18,2)", nullable=False)
    district = next(d for d in new_raw if d.full_name == "dbo.District")
    district.row_count = 12_000  # tiny -> small
    new_raw = [d for d in new_raw if d.full_name != "dbo.vw_OpenPOs"]
    new_raw.append(TableDoc(schema="dbo", name="VendorUploads"))
    new = merge(new_raw, Seed.load()).docs

    report = diff_docs(old, new)
    assert report.has_drift
    assert report.added == ["dbo.VendorUploads"]
    assert report.removed == ["dbo.vw_OpenPOs"]
    by = {c.name: c for c in report.changed}
    assert sorted(by["dbo.Vendors"].added_columns) == ["DateModified", "IsActive"]
    assert by["dbo.Vendors"].removed_columns == ["Active"]
    assert by["dbo.PO"].retyped_columns == ["Total money -> decimal(18,2)"]
    assert by["dbo.District"].tier_change.startswith("tiny -> small")
    md = report.to_markdown()
    assert "dbo.VendorUploads" in md and "Type changes" in md


def test_no_drift_on_identical_schema():
    docs = merge(fake_schema(), Seed.load()).docs
    assert not diff_docs(docs, copy.deepcopy(docs)).has_drift


def test_rebuild_reuses_unchanged_embeddings():
    store = SchemaStore(":memory:")
    emb = HashingEmbedder()
    docs = merge(fake_schema(), Seed.load()).docs
    first = store.rebuild(docs, emb)
    assert first["reused"] == 0
    docs[0].columns.append(Column("NewCol", "int"))
    second = store.rebuild(docs, emb)
    assert second["embedded"] == 1 and second["reused"] == len(docs) - 1


def test_refresh_apply_publishes_seed_only_edits(tmp_path):
    import yaml

    from eds_rag.cli import main
    from eds_rag.seed import DEFAULT_SEED

    snap, index, seed = tmp_path / "snap.json", tmp_path / "idx.db", tmp_path / "seed.yaml"
    save_snapshot(fake_schema(), snap)
    # Keep only annotations for tables that exist, so nothing else counts as drift.
    raw = yaml.safe_load(DEFAULT_SEED.read_text())
    present = {d.full_name for d in fake_schema()}
    raw["tables"] = {k: v for k, v in raw["tables"].items() if k in present}
    seed.write_text(yaml.safe_dump(raw))
    assert main(["build-index", "--snapshot", str(snap), "--index", str(index), "--seed", str(seed)]) == 0

    raw = yaml.safe_load(seed.read_text())
    raw["tables"]["dbo.Vendors"]["description"] = "Edited vendor description."
    seed.write_text(yaml.safe_dump(raw))
    # Seed edit only - no schema change - yet --apply must publish it.
    code = main(["refresh", "--snapshot", str(snap), "--index", str(index), "--seed", str(seed), "--apply"])
    assert code == 0  # not schema drift

    vendors = next(d for d in SchemaStore(index).all_docs() if d.full_name == "dbo.Vendors")
    assert vendors.description == "Edited vendor description."


def test_missing_seed_file_is_an_error(tmp_path):
    import pytest

    with pytest.raises(FileNotFoundError):
        Seed.load(tmp_path / "nope.yaml")


def test_exclude_name_patterns_drop_test_and_backup_objects():
    keep = ["PO", "DetailHold", "vw_LatestCrossRef", "vw_Savings1", "POTemp", "FreezeItems2015"]
    drop = [
        "POHeaderTest", "POHeader_Test", "vw_ReqTotalsByVendor_TEST", "CoverViewNewTest1",
        "TestFF", "dchtest", "PODetail_old", "BidItems_Old", "OrderBookDetailOld",
        "vw_ReqDetail_BK20241205", "Users_Kingston11718930_BK_20260708",
        "BidRequestItemMergeActions_Saved_101521", "POHeaderSummary_04232018",
        "EmailBlastAddresses08132012", "vw_ReqDetail-removed 12082010",
    ]
    docs = [TableDoc(schema="dbo", name=n) for n in keep + drop]
    res = merge(docs, Seed.load())
    names = {d.name for d in res.docs}
    assert set(keep) <= names
    assert not names & set(drop)
    assert res.excluded == sorted(f"dbo.{n}" for n in drop)


def test_seed_annotated_table_is_never_excluded():
    seed = Seed.load()
    seed.rules = {**seed.rules, "exclude_name_patterns": ["^PO$"]}
    res = merge([TableDoc(schema="dbo", name="PO")], seed)
    assert any(d.full_name == "dbo.PO" for d in res.docs)
    assert res.excluded == []


def test_local_seed_overlay_merges_on_top(tmp_path):
    local = tmp_path / "eds_seed.local.yaml"
    local.write_text(
        "rules:\n"
        "  column_gotchas:\n"
        "    PODate: Use the fiscal year.\n"
        "  exclude_name_patterns: ['^Scratch']\n"
        "domains:\n"
        "  reporting: {description: Our conventions., aliases: [fiscal year]}\n"
        "tables:\n"
        "  dbo.Vendors: {gotchas: [VendorIds 1 and 2 are one supplier.], aliases: [supplier, merchant]}\n"
        "  DBO.PO: {description: Overridden description.}\n",
        encoding="utf-8",
    )
    base = Seed.load()
    seed = Seed.load(local=local)
    # dicts merge, lists append (deduplicated), scalars replace
    assert seed.rules["column_gotchas"]["PODate"] == "Use the fiscal year."
    assert set(base.rules["column_gotchas"]) < set(seed.rules["column_gotchas"])
    assert seed.rules["exclude_name_patterns"][-1] == "^Scratch"
    assert len(seed.rules["exclude_name_patterns"]) == len(base.rules["exclude_name_patterns"]) + 1
    vendors = seed.tables["dbo.Vendors"]
    assert vendors["gotchas"] == ["VendorIds 1 and 2 are one supplier."]
    assert vendors["aliases"].count("supplier") == 1 and "merchant" in vendors["aliases"]
    assert vendors["description"] == base.tables["dbo.Vendors"]["description"]
    # table keys match case-insensitively instead of creating a duplicate entry
    assert "DBO.PO" not in seed.tables
    assert seed.tables["dbo.PO"]["description"] == "Overridden description."
    assert seed.tables["dbo.PO"]["aliases"] == base.tables["dbo.PO"]["aliases"]
    names = {d.full_name for d in merge([], seed).docs}
    assert "domain.reporting" in names


def test_missing_local_seed_is_an_error(tmp_path):
    import pytest

    with pytest.raises(FileNotFoundError):
        Seed.load(local=tmp_path / "nope.local.yaml")
