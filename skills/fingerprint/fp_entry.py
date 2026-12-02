import fingerprint


def run_batch(batch):
    return fingerprint.summarize(batch["records"], history=batch.get("history"))
