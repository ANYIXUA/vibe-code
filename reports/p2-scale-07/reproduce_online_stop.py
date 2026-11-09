"""Reproduce the frozen Run-01 scorer crash from its terminal trace. No model is used."""
from experiment import HERE, cases_and_rules, score_raw, verify_freeze
from protocol import read


def main():
    verify_freeze()
    run = HERE / "online/run-01"
    record = read(run / "runner-error.json")
    cases, rules = cases_and_rules()
    case = cases[0]
    assert record["case_id"] == case.id
    raw = read(run / "traces/001.json")
    exchanges = [read(path) for path in sorted((run / "http").glob("exchange-*.json"))]
    try:
        score_raw(case, rules[case.id], raw, exchanges)
    except AttributeError as exc:
        import traceback
        traceback.print_exc()
        if type(exc).__name__ != record["exception_type"] or str(exc) != record["message"]:
            raise
        print("Matched frozen runner failure. No grade was generated.")
    else:
        raise RuntimeError("The archived scorer failure did not reproduce")


if __name__ == "__main__":
    main()
