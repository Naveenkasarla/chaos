"""Offline check for the Aurora experiments, mirroring chaos_testing/common/chaos_test.py `render`:

* manifest values: ${config.attr}, ${env.VAR}, ${env.VAR:-default}
* templates/<fis|ssm>/<name>.<json|yml> must exist (TEMPLATES_DIR = repo root / templates)
* ssm_document_name is injected from experiment.ssm_document (must NOT be in parameters)
* every ${name} in the FIS template must be a manifest parameter; rendered text must contain no '$'
* rendered JSON parses, tags.Name is set, documentParameters keys exist in the SSM doc
plus extra checks the pipeline does not do: SSM allowedValues/allowedPattern, required params,
startAfter/target references, SSM step references, python compile and bash -n of the scripts.

Usage: python3 scripts/validate.py [repo_root]
"""
import glob, json, os, re, subprocess, sys, tempfile
import yaml

ROOT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
TEMPLATES = os.path.join(ROOT, "templates")
EXPERIMENTS = os.path.join(ROOT, "chaos_testing")
CONFIG = {"environment_name": "evte2", "region": "us-gov-east-1", "account_id": "000000000000",
          "fis_iam_role_arn": "arn:aws-us-gov:iam::000000000000:role/dryrun",
          "ssm_automation_role_arn": "arn:aws-us-gov:iam::000000000000:role/dryrun"}
REF = re.compile(r"\$\{(config|env)\.(\w+)(?::-([^}]*))?\}")
PLACEHOLDER = re.compile(r"\$\{(\w+)\}")
errors, warns = [], []


def resolve(key, value):
    def repl(m):
        source, name, default = m.groups()
        if source == "config":
            if name not in CONFIG:
                raise ValueError(f"parameter {key}: Config attribute {name} not known to this check (verify it exists)")
            return CONFIG[name]
        val = os.environ.get(name) or default
        if val is None:
            raise ValueError(f"parameter {key}: env var {name} not set and no default given")
        return val
    return REF.sub(repl, str(value))


# ---- SSM documents -----------------------------------------------------------------------------
docs = {}
for p in glob.glob(f"{TEMPLATES}/ssm/*.yml"):
    name = os.path.basename(p)[:-4]
    d = yaml.safe_load(open(p))
    docs[name] = d
    if str(d.get("schemaVersion")) != "0.3":
        errors.append(f"{name}: schemaVersion is not 0.3, pipeline would register it as a Command doc")
    steps = {s["name"]: s for s in d["mainSteps"]}
    for s in d["mainSteps"]:
        for c in s.get("inputs", {}).get("Choices", []):
            if c["NextStep"] not in steps:
                errors.append(f"{name}: branch -> missing step {c['NextStep']}")
        if s.get("nextStep") and s["nextStep"] not in steps:
            errors.append(f"{name}: nextStep missing {s['nextStep']}")
        if s["action"] == "aws:executeScript":
            compile(s["inputs"]["Script"], f"{name}:{s['name']}", "exec")
        if s["action"] == "aws:runCommand":
            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
                f.write(re.sub(r"{{ \w+ }}", "x", s["inputs"]["Parameters"]["commands"][0]))
            r = subprocess.run(["bash", "-n", f.name], capture_output=True, text=True)
            if r.returncode:
                errors.append(f"{name}:{s['name']} bash -n: {r.stderr}")
    for ref in re.findall(r"{{ ([\w:.]+) }}", json.dumps(d["mainSteps"])):
        if ref not in d["parameters"] and not ref.startswith(("automation:", "global:")) and ref.split(".")[0] not in steps:
            errors.append(f"{name}: unknown reference {{{{ {ref} }}}}")

# ---- experiments -------------------------------------------------------------------------------
used_t, used_d = set(), set()
for mp in sorted(glob.glob(f"{EXPERIMENTS}/**/manifest.yml", recursive=True)):
    exp = os.path.relpath(os.path.dirname(mp), EXPERIMENTS)
    try:
        m = yaml.safe_load(open(mp)) or {}
        e = m.get("experiment") or {}
        for key, folder, ext in (("fis_document", "fis", "json"), ("ssm_document", "ssm", "yml")):
            if not e.get(key):
                raise ValueError(f"experiment.{key} is required")
            if not os.path.isfile(f"{TEMPLATES}/{folder}/{e[key]}.{ext}"):
                raise ValueError(f"templates/{folder}/{e[key]}.{ext} not found")
        params = {k: resolve(k, v) for k, v in (m.get("parameters") or {}).items()}
        if "ssm_document_name" in params:
            raise ValueError("remove parameters.ssm_document_name; it comes from experiment.ssm_document")
        params["ssm_document_name"] = e["ssm_document"]
    except ValueError as ex:
        errors.append(f"{exp}: {ex}")
        continue
    fis_name, ssm_name = e["fis_document"], e["ssm_document"]
    used_t.add(fis_name); used_d.add(ssm_name)
    text = open(f"{TEMPLATES}/fis/{fis_name}.json").read()
    missing = sorted(set(PLACEHOLDER.findall(text)) - set(params))
    if missing:
        errors.append(f"{exp}: placeholders missing from manifest: {missing}")
        continue
    for k in sorted(set(params) - set(PLACEHOLDER.findall(text)) - {"ssm_document_name"}):
        warns.append(f"{exp}: parameter {k} not used by {fis_name}")
    for k, v in params.items():
        text = text.replace("${%s}" % k, v)
    if "$" in text:
        errors.append(f"{exp}: rendered template still contains '$'")
        continue
    t = json.loads(text)
    if not (t.get("tags") or {}).get("Name"):
        errors.append(f"{exp}: tags.Name missing")
    acts, dparams = t["actions"], docs[ssm_name]["parameters"]
    for an, a in acts.items():
        for s in a.get("startAfter", []):
            if s not in acts:
                errors.append(f"{exp}: {an} startAfter unknown {s}")
        for tv in a.get("targets", {}).values():
            if tv not in t["targets"]:
                errors.append(f"{exp}: {an} target unknown {tv}")
        raw = (a.get("parameters") or {}).get("documentParameters")
        if not raw:
            continue
        if not a["parameters"]["documentArn"].endswith(":document/" + ssm_name):
            errors.append(f"{exp}: {an} documentArn does not point at {ssm_name}")
        dp = json.loads(raw)
        for k, v in dp.items():
            if k not in dparams:
                errors.append(f"{exp}: {an} passes {k}, not defined in {ssm_name}")
                continue
            spec = dparams[k]
            if "allowedValues" in spec and v not in spec["allowedValues"]:
                errors.append(f"{exp}: {an} {k}={v!r} not in {spec['allowedValues']}")
            if "allowedPattern" in spec and not re.search(spec["allowedPattern"], v):
                errors.append(f"{exp}: {an} {k}={v!r} fails {spec['allowedPattern']}")
        for k, spec in dparams.items():
            if "default" not in spec and k not in dp:
                errors.append(f"{exp}: {an} missing required {k}")
    for sc in t["stopConditions"]:
        if sc["source"] != "aws:cloudwatch:alarm":
            errors.append(f"{exp}: stop condition source {sc['source']}")
    names = t["tags"]["Name"]
    print(f"OK {exp:14s} Name={names!r:42s} {fis_name} + {ssm_name}")

for n in docs:
    if n not in used_d:
        warns.append(f"SSM doc {n} not used by any manifest")
for p in glob.glob(f"{TEMPLATES}/fis/*.json"):
    if os.path.basename(p)[:-5] not in used_t:
        warns.append(f"FIS template {os.path.basename(p)} not used by any manifest")
print("\nWARNINGS:\n  " + "\n  ".join(warns) if warns else "\nno warnings")
print("ERRORS:\n  " + "\n  ".join(errors) if errors else "no errors")
sys.exit(1 if errors else 0)
