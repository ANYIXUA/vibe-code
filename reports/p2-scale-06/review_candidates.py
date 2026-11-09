"""Print source-linked Verifier candidates for a completed ordinal range."""
import argparse

from inspect_history import HERE, read, rejected_answers


def candidates(directory, start, end):
    for index in range(start, end + 1):
        score = read(directory / "scores" / f"{index:03}.json")
        trace = read(directory / "traces" / f"{index:03}.json")["trace"]
        exchanges = [read(directory / "http" / f"exchange-{i:05}.json") for i in score["http_exchanges"]]
        for row in rejected_answers(directory, trace, exchanges):
            declarations = {s.split()[1] for s in row["missing"] if s.startswith("declare ")}
            if not declarations:
                continue
            print(index, score["case_id"], row["turn"], sorted(declarations), row.get("exchange"))
            for detection in row.get("detections", ()):
                if detection["tool"] not in declarations:
                    continue
                span = detection["span"]
                offset = row["final_answer"].find(span)
                context = row["final_answer"][max(0, offset - 75):offset] if offset >= 0 else ""
                print("   ", detection["tool"], (context + " → " + span[:185]).replace("\n", "\\n"))


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("start", type=int)
    cli.add_argument("end", type=int)
    args = cli.parse_args()
    candidates(HERE / "dev-run-001-bailian", args.start, args.end)

