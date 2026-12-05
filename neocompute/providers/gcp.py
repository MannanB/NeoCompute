"""Google Cloud provider: Google Cloud Batch, paid for with your free credit.

New Google Cloud accounts get trial credit (about $300 for 90 days). Trial
accounts cannot use GPUs, but upgrading to a paid account keeps the
remaining credit until it expires, and GPU quota can then be requested.
This provider spends that credit and nothing else:

* every offer is priced (Cloud Billing catalog, or your ``prices``) and
  draws on a ``gcp_credit`` allowance of ``credit_usd``, counted from
  ``credit_as_of`` (when you read the balance) and ending at
  ``credit_expires``;
* with ``free_only`` (the default) a job runs only if the credit left
  covers its full timeout at that price and the credit does not expire
  before the timeout would end;
* the credit is tracked locally: Google has no API for the remaining trial
  credit. Anything else in the project also uses it, so update
  ``credit_usd`` and ``credit_as_of`` from the billing console now and
  then. **Once the credit is gone, a paid account bills your card**: set a
  budget alert in Google Cloud too.

Each job is a Batch job with one task on one VM: a CPU machine, or an N1
with a T4, a G2 (L4) or an A2 (A100), with GPU drivers installed by Batch.
The task script installs ``uv``, which installs the requested Python, and
runs the bootstrap; ``max_run_duration`` is the job's timeout, so Batch
stops the VM even if this client goes away. Batch deletes the VM when the
task ends. Job files travel through ``Config.storage``; ``gs://`` buckets
are reached with the VM's service account, so no key is sent anywhere.

Prices: the Compute Engine SKU catalog is read once a day (vCPU, memory
and GPU SKUs for the region, on-demand or Spot). A SKU must match exactly
one catalog entry; otherwise the price is unknown and the offer is never
used under ``free_only``. ``price_margin`` (1.15) covers the boot disk,
VM start-up and logging, which are billed too. GPU quota is read from
Compute Engine: an offer without quota in the region is shown as
unavailable, with the reason.

Options: ``project`` (default: ``GOOGLE_CLOUD_PROJECT`` or the ADC project),
``region`` ("us-central1"), ``credit_usd``, ``credit_as_of``,
``credit_expires`` (ISO dates; all three needed to use the credit),
``machines`` (default all), ``spot`` (False), ``prices`` (machine ->
USD/hour, replaces the catalog), ``price_margin`` (1.15), ``boot_disk_gb``
(50), ``service_account``, ``max_concurrency`` (4).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from neocompute.core import bundle
from neocompute.core.job import FailureKind, JobHandle, JobState, JobStatus
from neocompute.core.quota import QuotaPolicy
from neocompute.core.resources import Capabilities, ComputeOffer, GPUOffer
from neocompute.core.workload import Workload
from neocompute.errors import ConfigError, InfrastructureError
from neocompute.providers.base import Provider, ProviderStore
from neocompute.runtime import bootstrap
from neocompute.storage import ArtifactStore, Storage, open_storage

if TYPE_CHECKING:
    from neocompute.config import Config

QUOTA_NAME = "gcp_credit"
COMPUTE_SERVICE = "services/6F81-5844-456A"  # Compute Engine in the Cloud Billing catalog
_CATALOG_TTL = 86400.0
_QUOTA_TTL = 600.0
# Batch's reserved exit codes (50001-59999).
EXIT_PREEMPTED = 50001
EXIT_TIMEOUT = 50005

# Catalog entries that are never the plain on-demand or Spot price of a VM part.
_EXCLUDE = (
    "commitment", "dws", "reserved", "sole tenancy", "custom", "extended", "calendar",
    "flex", "premium", "confidential", "workstation", "license",
)  # fmt: skip


@dataclass(frozen=True)
class Machine:
    machine_type: str
    family: str  # SKU description prefix for vCPU and memory, e.g. "N1 Predefined"
    cpu: int
    memory_gb: float
    gpu: str | None = None  # display type
    gpu_count: int = 0
    vram_gb: float | None = None
    accelerator: str | None = None  # Compute Engine accelerator type to attach (N1 only)
    gpu_sku: tuple[str, ...] = ()  # words a GPU SKU description must contain
    gpu_sku_exclude: tuple[str, ...] = ()
    quota_metric: str | None = None


MACHINES: dict[str, Machine] = {
    "cpu": Machine("e2-standard-4", "E2 Instance", 4, 16),
    "t4": Machine(
        "n1-standard-4", "N1 Predefined Instance", 4, 15, "T4", 1, 16, "nvidia-tesla-t4", ("t4", "gpu"), (), "NVIDIA_T4_GPUS"
    ),
    "l4": Machine("g2-standard-4", "G2 Instance", 4, 16, "L4", 1, 24, None, ("l4", "gpu"), (), "NVIDIA_L4_GPUS"),
    "a100": Machine(
        "a2-highgpu-1g", "A2 Instance", 12, 85, "A100", 1, 40, None, ("a100", "gpu"), ("80gb",), "NVIDIA_A100_GPUS"
    ),
}


def _parse_time(value: str | date | datetime | None, name: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ConfigError(f"gcp: {name} must be an ISO date like 2027-03-01, not {value!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _adc_present() -> bool:
    if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        return True
    config_dir = os.environ.get("CLOUDSDK_CONFIG", str(Path.home() / ".config" / "gcloud"))
    return (Path(config_dir) / "application_default_credentials.json").exists()


# Pricing


def _sku_matches(sku: dict[str, Any], region: str, spot: bool, include: tuple[str, ...], exclude: tuple[str, ...]) -> bool:
    text = sku["description"].lower()
    if region not in sku["regions"]:
        return False
    if spot != ("spot" in text or "preemptible" in text):
        return False
    if any(word in text for word in (*_EXCLUDE, *exclude)):
        return False
    return all(word.lower() in text for word in include)


def _unique(skus: list[dict[str, Any]], **match: Any) -> dict[str, Any] | None:
    found = [s for s in skus if _sku_matches(s, **match)]
    return found[0] if len(found) == 1 else None


def price_from_catalog(machine: Machine, skus: list[dict[str, Any]], region: str, spot: bool) -> tuple[float | None, str]:
    """Hourly list price of ``machine`` in ``region``, and how it was found (or why not)."""
    prefix = ("spot preemptible " if spot else "") + machine.family.lower() + " "
    family = [s for s in skus if s["description"].lower().startswith(prefix)]
    core = _unique(family, region=region, spot=spot, include=("core",), exclude=())
    ram = _unique(family, region=region, spot=spot, include=("ram",), exclude=())
    if core is None or ram is None:
        return None, f"no unique catalog price for {machine.family} vCPU/memory in {region}"
    total = core["price"] * machine.cpu + ram["price"] * machine.memory_gb
    used = [core["description"], ram["description"]]
    if machine.gpu_count:
        gpu = _unique(skus, region=region, spot=spot, include=machine.gpu_sku, exclude=machine.gpu_sku_exclude)
        if gpu is None:
            return None, f"no unique catalog price for {machine.gpu} GPUs in {region}"
        total += gpu["price"] * machine.gpu_count
        used.append(gpu["description"])
    return total, "; ".join(used)


# Google Cloud access (the only part that talks to Google)


class GcpApi:
    def __init__(self, project: str, region: str) -> None:
        self.project = project
        self.region = region

    def list_skus(self) -> list[dict[str, Any]]:
        """Compute Engine SKUs: description, regions, and the highest tier's USD unit price."""
        from google.cloud import billing_v1

        skus = []
        for sku in billing_v1.CloudCatalogClient().list_skus(parent=COMPUTE_SERVICE, currency_code="USD"):
            if not sku.pricing_info:
                continue
            rates = sku.pricing_info[-1].pricing_expression.tiered_rates
            if not rates:
                continue
            price = max(r.unit_price.units + r.unit_price.nanos / 1e9 for r in rates)
            skus.append(
                {
                    "description": sku.description,
                    "regions": list(sku.service_regions),
                    "usage_type": sku.category.usage_type,
                    "unit": sku.pricing_info[-1].pricing_expression.usage_unit,
                    "price": price,
                }
            )
        return skus

    def gpu_quota(self) -> dict[str, float]:
        """GPUs left per quota metric in the region, and ``GPUS_ALL_REGIONS`` for the project."""
        from google.cloud import compute_v1

        left: dict[str, float] = {}
        region = compute_v1.RegionsClient().get(project=self.project, region=self.region)
        for quota in region.quotas:
            left[quota.metric] = quota.limit - quota.usage
        project = compute_v1.ProjectsClient().get(project=self.project)
        for quota in project.quotas:
            if quota.metric == "GPUS_ALL_REGIONS":
                left["GPUS_ALL_REGIONS"] = quota.limit - quota.usage
        return left

    def create_job(self, request: dict[str, Any]) -> str:
        from google.cloud import batch_v1

        job = build_batch_job(request)
        created = batch_v1.BatchServiceClient().create_job(
            parent=f"projects/{self.project}/locations/{self.region}",
            job_id=request["job_name"],
            job=job,
        )
        return created.name

    def get_job(self, name: str) -> dict[str, Any]:
        from google.cloud import batch_v1

        job = batch_v1.BatchServiceClient().get_job(name=name)
        events = list(job.status.status_events)
        exit_codes = [e.task_execution.exit_code for e in events if e.task_execution and e.task_execution.exit_code]
        run = job.status.run_duration
        return {
            "state": batch_v1.JobStatus.State(job.status.state).name,
            "uid": job.uid,
            "exit_codes": exit_codes,
            "events": [e.description for e in events],
            "run_seconds": run.total_seconds() if run else None,
        }

    def cancel_job(self, name: str) -> None:
        from google.cloud import batch_v1

        batch_v1.BatchServiceClient().cancel_job(name=name)

    def delete_job(self, name: str) -> None:
        from google.api_core.exceptions import NotFound
        from google.cloud import batch_v1

        try:
            batch_v1.BatchServiceClient().delete_job(name=name)
        except NotFound:
            pass

    def logs(self, job_uid: str) -> str:
        if importlib.util.find_spec("google.cloud.logging_v2") is None:
            return "(install google-cloud-logging to read Batch task logs)"
        from google.cloud import logging_v2

        client = logging_v2.Client(project=self.project)
        log_filter = f'logName="projects/{self.project}/logs/batch_task_logs" AND labels.job_uid="{job_uid}"'
        entries = client.list_entries(filter_=log_filter, order_by=logging_v2.ASCENDING, max_results=5000)
        return "\n".join(str(e.payload) for e in entries)


def build_batch_job(request: dict[str, Any]) -> Any:
    """The Batch ``Job`` for a request made by ``GcpProvider.submit`` (no network)."""
    from google.cloud import batch_v1
    from google.protobuf import duration_pb2

    AP = batch_v1.AllocationPolicy
    machine: Machine = MACHINES[request["machine"]]
    policy = AP.InstancePolicy(
        machine_type=machine.machine_type,
        provisioning_model=AP.ProvisioningModel.SPOT if request["spot"] else AP.ProvisioningModel.STANDARD,
        boot_disk=AP.Disk(size_gb=request["boot_disk_gb"]),
    )
    if machine.accelerator:
        policy.accelerators = [AP.Accelerator(type_=machine.accelerator, count=machine.gpu_count)]
    instance = AP.InstancePolicyOrTemplate(policy=policy, install_gpu_drivers=bool(machine.gpu_count))
    allocation = AP(
        instances=[instance],
        location=AP.LocationPolicy(allowed_locations=[f"regions/{request['region']}"]),
        labels={"neocompute-job": request["job_name"]},
    )
    if request.get("service_account"):
        allocation.service_account = batch_v1.ServiceAccount(email=request["service_account"])
    task = batch_v1.TaskSpec(
        runnables=[batch_v1.Runnable(script=batch_v1.Runnable.Script(text=request["script"]))],
        max_run_duration=duration_pb2.Duration(seconds=int(request["timeout"])),
        max_retry_count=0,  # neocompute fails over itself, possibly to another provider
        environment=batch_v1.Environment(variables=request["env"]),
    )
    return batch_v1.Job(
        task_groups=[batch_v1.TaskGroup(task_spec=task, task_count=1)],
        allocation_policy=allocation,
        labels={"neocompute": "1"},
        logs_policy=batch_v1.LogsPolicy(destination=batch_v1.LogsPolicy.Destination.CLOUD_LOGGING),
    )


def task_script(bootstrap_script: str, python_version: str, requirements: Iterable[str] = ()) -> str:
    """Shell for the Batch task: install uv, then run the bootstrap with the requested Python."""
    marker = "NEOCOMPUTE_BOOTSTRAP_EOF"
    if marker in bootstrap_script:
        raise ValueError("bootstrap script contains the heredoc marker")
    return (
        "set -eu\n"
        'export HOME="${HOME:-/root}"\n'
        'WORK="$(mktemp -d)" && cd "$WORK"\n'
        'command -v "$HOME/.local/bin/uv" >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh\n'
        f"cat > bootstrap.py <<'{marker}'\n{bootstrap_script}\n{marker}\n"
        f'exec "$HOME/.local/bin/uv" run --no-project --python {python_version}{bootstrap.uv_with(requirements)} python bootstrap.py\n'
    )


class GcpProvider(Provider):
    name = "gcp"

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        project: str | None = None,
        region: str = "us-central1",
        credit_usd: float = 0.0,
        credit_as_of: str | date | datetime | None = None,
        credit_expires: str | date | datetime | None = None,
        machines: tuple[str, ...] | list[str] = tuple(MACHINES),
        spot: bool = False,
        prices: dict[str, float] | None = None,
        price_margin: float = 1.15,
        boot_disk_gb: int = 50,
        service_account: str | None = None,
        max_concurrency: int = 4,
        storage: Storage | None = None,
        api: Any = None,
    ) -> None:
        unknown = [m for m in machines if m not in MACHINES]
        if unknown:
            raise ConfigError(f"Unknown gcp machines {unknown}; known: {', '.join(MACHINES)}")
        if price_margin < 1:
            raise ConfigError("gcp: price_margin must be at least 1")
        self.prices = {k: float(v) for k, v in (prices or {}).items()}
        if any(v <= 0 for v in self.prices.values()):
            raise ConfigError("gcp: prices must be positive USD per hour")
        self.credit_usd = float(credit_usd)
        self.credit_as_of = _parse_time(credit_as_of, "credit_as_of")
        self.credit_expires = _parse_time(credit_expires, "credit_expires")
        if self.credit_usd > 0 and (self.credit_as_of is None or self.credit_expires is None):
            raise ConfigError(
                "gcp: credit_usd needs credit_as_of (when you read the balance) and credit_expires "
                "(from the billing console), so neocompute never counts more credit than you have"
            )
        self.root = Path(root).expanduser().absolute()
        self.project = project or os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("CLOUDSDK_CORE_PROJECT")
        self.region = region
        self.machines = tuple(machines)
        self.spot = spot
        self.price_margin = price_margin
        self.boot_disk_gb = boot_disk_gb
        self.service_account = service_account
        self.max_concurrency = max_concurrency
        self._storage = storage
        self._api = api
        self._quota_cache: tuple[float, dict[str, float]] | None = None

    @classmethod
    def from_config(cls, options: dict[str, Any], config: Config) -> GcpProvider:
        root = options.pop("root", config.state_dir / "gcp")
        storage = open_storage(config.storage, **config.storage_options) if config.storage else None
        return cls(root, storage=storage, **options)

    @classmethod
    def availability(cls, options: dict[str, Any]) -> str | None:
        if options.get("api") is None and importlib.util.find_spec("google.cloud.batch_v1") is None:
            return "not installed (pip install 'neocompute[gcp]')"
        if options.get("api") is None and not _adc_present():
            return "no credentials (run `gcloud auth application-default login`)"
        if not (options.get("project") or os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("CLOUDSDK_CORE_PROJECT")):
            return "no project (set the 'project' option or GOOGLE_CLOUD_PROJECT)"
        return None

    @property
    def api(self) -> Any:
        if self._api is None:
            if not self.project:
                raise ConfigError("gcp: no project")
            self._api = GcpApi(self.project, self.region)
        return self._api

    def storage(self) -> Storage:
        storage = self._storage
        reason = None if storage is None else storage.reachable_from(self.name)
        if storage is None or reason is not None:
            raise ConfigError(
                "The gcp provider moves job files through storage: set Config.storage to a gs:// bucket "
                "(reached with the VM's service account) or s3:// / hf://buckets/..."
                + (f" ({reason})" if reason else "")
            )
        return storage

    async def store(self) -> ProviderStore | None:
        """The ``gs://`` storage, if that is what is configured: jobs reach it with the VM's account."""
        storage = self._storage
        if storage is None or not storage.url.startswith(("gs://", "gcs://")):
            return None
        return ProviderStore(
            url=storage.url_for("store"),
            options=storage.remote_options(),
            requirements=tuple(storage.remote_requirements()),
            client_url=storage.url_for("store"),
            client_options=dict(storage.options),
        )

    # Discovery

    def capabilities(self) -> Capabilities:
        return Capabilities(
            gpu=True,
            custom_images=True,
            code_mounts=True,
            volumes=True,
            secrets=True,
            cancellation=True,
            logs=True,
            quota_discovery=False,
            max_timeout=7 * 24 * 3600,
            max_concurrency=self.max_concurrency,
            notes=(
                "Spends your Google Cloud credit, tracked locally; a paid account bills your card once it is gone.",
                "Secrets are plain Batch environment variables; prefer gs:// storage, which needs none.",
            ),
        )

    def _cache_file(self) -> Path:
        return self.root / "skus.json"

    async def _skus(self) -> list[dict[str, Any]]:
        path = self._cache_file()
        if path.exists() and time.time() - path.stat().st_mtime < _CATALOG_TTL:
            return json.loads(path.read_text(encoding="utf-8"))
        skus = await asyncio.to_thread(self.api.list_skus)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(skus), encoding="utf-8")
        tmp.replace(path)
        return skus

    async def _gpu_quota(self) -> dict[str, float] | None:
        if self._quota_cache is None or time.monotonic() - self._quota_cache[0] > _QUOTA_TTL:
            try:
                self._quota_cache = (time.monotonic(), await asyncio.to_thread(self.api.gpu_quota))
            except Exception:  # advisory only: Batch itself refuses a job without quota
                return None
        return self._quota_cache[1]

    async def offers(self) -> list[ComputeOffer]:
        self.storage()
        needs_catalog = any(m not in self.prices for m in self.machines)
        skus = await self._skus() if needs_catalog else []
        quota = await self._gpu_quota()
        offers = []
        for name in self.machines:
            machine = MACHINES[name]
            if name in self.prices:
                price: float | None = self.prices[name]
            else:
                price, _ = price_from_catalog(machine, skus, self.region, self.spot)
                price = None if price is None else round(price * self.price_margin, 6)
            available, reason = True, None
            if machine.quota_metric and quota is not None:
                regional = quota.get(machine.quota_metric, 0.0)
                total = quota.get("GPUS_ALL_REGIONS", float(machine.gpu_count))
                if regional < machine.gpu_count or total < machine.gpu_count:
                    available = False
                    reason = f"no {machine.gpu} GPU quota in {self.region} (request it under IAM & Admin > Quotas)"
            offers.append(
                ComputeOffer(
                    provider=self.name,
                    name=name,
                    gpu=GPUOffer(type=machine.gpu, count=machine.gpu_count, vram_gb=machine.vram_gb) if machine.gpu else None,
                    cpu=float(machine.cpu),
                    memory_gb=float(machine.memory_gb),
                    price_per_hour=price,
                    quota=QUOTA_NAME if self.credit_usd > 0 else None,
                    max_timeout=7 * 24 * 3600,
                    available=available,
                    unavailable_reason=reason,
                )
            )
        return offers

    def quota_policies(self) -> list[QuotaPolicy]:
        if self.credit_usd <= 0:
            return []
        return [
            QuotaPolicy(
                name=QUOTA_NAME,
                unit="usd",
                limit=self.credit_usd,
                period="none",
                starts_at=self.credit_as_of,
                expires_at=self.credit_expires,
            )
        ]

    # Job lifecycle

    async def submit(self, workload: Workload, job_id: str, offer: ComputeOffer) -> JobHandle:
        storage = self.storage()
        prefix = f"jobs/{job_id}"
        files = await asyncio.to_thread(bundle.job_files, workload)
        await asyncio.to_thread(storage._prepare)
        await asyncio.gather(*(storage.put(f"{prefix}/{name}", data) for name, data in files.items()))
        runtime = await ArtifactStore(storage).put(bundle.runtime_archive(), suffix=".zip")
        requirements = bundle.requirements(workload, storage.remote_requirements())
        script = bootstrap.render(
            python_version=workload.image.python_version,
            requirements=requirements,
            runtime_url=runtime.url,
            runtime_sha256=runtime.sha256,
            job_url=storage.url_for(prefix),
            storage_options=storage.remote_options(),
        )
        job_name = "nc-" + job_id.lower().replace("_", "-")
        request = {
            "job_name": job_name,
            "machine": offer.name,
            "region": self.region,
            "spot": self.spot,
            "boot_disk_gb": self.boot_disk_gb,
            "service_account": self.service_account,
            "timeout": workload.resources.timeout,
            "script": task_script(script, workload.image.python_version, requirements),
            "env": {"PYTHONUNBUFFERED": "1", **workload.env, **storage.remote_secrets(), **workload.secrets},
        }
        try:
            name = await asyncio.to_thread(self.api.create_job, request)
        except Exception as exc:
            await storage.delete_prefix(prefix)
            raise InfrastructureError(f"Google Cloud Batch rejected the job: {exc}", job_id=job_id) from exc
        return JobHandle(
            job_id=job_id,
            provider=self.name,
            provider_job_id=name,
            function=workload.name,
            data={"prefix": prefix, "machine": offer.name, "timeout": workload.resources.timeout},
        )

    def _cancel_marker(self, job_id: str) -> Path:
        return self.root / "cancelled" / job_id

    async def status(self, handle: JobHandle) -> JobStatus:
        info = await asyncio.to_thread(self.api.get_job, handle.provider_job_id)
        state, codes = info["state"], info["exit_codes"]
        message = info["events"][-1] if info["events"] else f"Batch state {state}"
        common = {"message": message, "runtime_seconds": info.get("run_seconds")}
        if state in ("STATE_UNSPECIFIED", "QUEUED", "SCHEDULED"):
            return JobStatus(state=JobState.PENDING, **common)
        if state == "RUNNING":
            return JobStatus(state=JobState.RUNNING, **common)
        if state == "SUCCEEDED":
            return JobStatus(state=JobState.SUCCEEDED, exit_code=0, **common)
        if state in ("CANCELLED", "CANCELLATION_IN_PROGRESS") or self._cancel_marker(handle.job_id).exists():
            return JobStatus(state=JobState.CANCELLED, failure=FailureKind.CANCELLED, **common)
        code = codes[-1] if codes else None
        if code == EXIT_TIMEOUT:
            return JobStatus(state=JobState.FAILED, failure=FailureKind.TIMEOUT, exit_code=code, **common)
        # Preemption (50001), lost VMs (other 5xxxx), or the bootstrap exiting without a result:
        # infrastructure, so the call may fail over. A function error still delivers result.pkl.
        return JobStatus(state=JobState.FAILED, failure=FailureKind.INFRASTRUCTURE, exit_code=code, **common)

    async def fetch_outputs(self, handle: JobHandle, names: list[str]) -> dict[str, bytes]:
        storage = self.storage()
        found: dict[str, bytes] = {}
        for name in names:
            try:
                found[name] = await storage.get(f"{handle.data['prefix']}/{name}")
            except FileNotFoundError:
                pass
        return found

    async def logs(self, handle: JobHandle) -> str:
        info = await asyncio.to_thread(self.api.get_job, handle.provider_job_id)
        return await asyncio.to_thread(self.api.logs, info["uid"])

    async def cancel(self, handle: JobHandle) -> None:
        if (await self.status(handle)).state.is_terminal:
            return
        marker = self._cancel_marker(handle.job_id)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        await asyncio.to_thread(self.api.cancel_job, handle.provider_job_id)

    async def cleanup(self, handle: JobHandle) -> None:
        await self.cancel(handle)
        await asyncio.to_thread(self.api.delete_job, handle.provider_job_id)
        await self.storage().delete_prefix(handle.data["prefix"])
        self._cancel_marker(handle.job_id).unlink(missing_ok=True)
