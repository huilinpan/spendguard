"""SG-24 合同结构隔离和离线评测真实性。"""
import pytest

from spendguard.cases.review_ablation import build_ablation_dataset, verify_split_isolation


def test_sg15_labels_alone_do_not_prove_distinct_wording():
    from spendguard.cases.contract_holdout import check_structures
    old = build_ablation_dataset()
    assert verify_split_isolation(old)["isolated"]
    with pytest.raises(ValueError, match="结构"):
        check_structures(old)


def test_frozen_holdout_and_offline_metrics(monkeypatch):
    from spendguard.cases.contract_holdout import build_cases, evaluate, check_structures, fingerprint, FROZEN
    import socket

    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("离线评测不能联网"))
    cases = build_cases()
    assert len(cases) == 48 and len({c.case_id for c in cases}) == 48
    assert check_structures(cases) == {"dev": 6, "holdout": 6}
    assert fingerprint(cases) == FROZEN
    assert verify_split_isolation(cases)["balanced"]
    result = evaluate()
    assert result == evaluate() == evaluate()
    assert result["real_model_calls"] == 0
    assert result["decision"] == "keep_rule_baseline"
    for split in ("dev", "holdout"):
        base, challenger = (result[split][k] for k in ("rule_baseline", "independent_source_reviewer"))
        assert base["total_catches"] == base["missed_anomalies"] == 6
        assert challenger["added_catches"] == challenger["total_catches"] - base["total_catches"]
        assert challenger["total_catches"] + challenger["missed_anomalies"] == 12
        assert challenger["manual_escalations"] == challenger["total_catches"] + challenger["false_escalations"]
        assert "simulated_cost_cny" in challenger and "total_cost_cny" not in challenger
    assert result["holdout"]["independent_source_reviewer"]["false_escalations"] > 0
    assert result["holdout"]["independent_source_reviewer"]["missed_anomalies"] > 0


def test_relabeling_same_clause_does_not_pass():
    from spendguard.cases.contract_holdout import build_cases, check_structures
    cases = list(build_cases())
    first = cases[0]
    for i in range(24, 28):
        other = cases[i]
        source = first.bundle.main_contract_text.replace(first.contract_id, other.contract_id)
        source = source.replace(first.supplier, other.supplier).replace("30%", "77%")
        cases[i] = other.model_copy(update={"bundle": other.bundle.model_copy(update={"main_contract_text": source})})
    with pytest.raises(ValueError, match="结构"):
        check_structures(tuple(cases))
