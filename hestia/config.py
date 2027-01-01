"""Operator configuration. Secrets stay in env; nothing is baked into the image."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from hestia.db import is_postgres_url
from hestia.docker_host import (
    assert_operator_docker_host,
    client_env,
    resolve_allow_host_docker,
    resolve_docker_cert_path,
    resolve_docker_host,
    resolve_docker_tls_verify,
    runsc_available,
)
from hestia.hub_billing import parse_hub_keys
from hestia.limits import DEFAULT_MAX_BODY_BYTES, resolve_max_body_bytes
from hestia.subnets import (
    DEFAULT_TENANT_SUBNET_POOL,
    NETWORK_PREFIX_RE,
    parse_subnet_pool,
    pool_capacity,
)

# An empty HESTIA_DOCKER_HOST (allowed only with HESTIA_ALLOW_HOST_DOCKER=1) means
# the local default engine. Without pinning the context, the CLI would follow
# whatever `docker context use` last selected, which can be a plaintext tcp://
# endpoint the plaintext-TCP check above never saw.
DEFAULT_ENGINE_ENV = {"DOCKER_CONTEXT": "default"}


def refuse_unbound_setting() -> None:
    """Say that HESTIA_PAYMENT_REQUIRE_BINDING=0 no longer does anything.

    There is no unbound payment any more. A plain transfer to the payout address says
    nothing about who paid: its hash is public the moment it is mined, so whoever presents
    it first takes the call and the buyer who paid is refused as "already spent". Every
    payment must carry the EIP-3009 authorization over a nonce committed to the buyer's
    secret; an operator who still sets the switch to 0 is told so rather than left
    believing it works.
    """
    raw = os.environ.get("HESTIA_PAYMENT_REQUIRE_BINDING", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        logging.getLogger("hestia.config").error(
            "HESTIA_PAYMENT_REQUIRE_BINDING=%s is ignored: an unbound payment is a plain "
            "transfer anyone who saw it on chain could redeem first, so every payment is "
            "bound to a nonce this hearth minted. Remove the setting.", raw,
        )


DEFAULT_RESERVED_PREFIXES = ("aicom", "aimarket", "modelmarket")


def _truthy(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _csv(name: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in os.environ.get(name, "").split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    public_base: str
    data_dir: Path
    runtime: str
    deploy_token: str
    max_tenants: int
    max_body_bytes: int
    max_tenant_response_bytes: int
    tenant_cpu: str
    tenant_memory_mb: int
    tenant_pids: int
    hub_url: str
    auto_announce: bool
    themis_url: str
    admit_review: bool
    docker_bin: str
    docker_host: str
    docker_tls_verify: bool
    docker_cert_path: str
    allow_host_docker: bool
    allow_image_digests: frozenset[str]
    egress_allowlist: tuple[str, ...]
    tenant_network: str
    replicas: int
    payments_enabled: bool
    payment_chain: str
    payment_token: str
    payment_token_contract: str
    payment_decimals: int
    payment_rpc_url: str
    payment_min_confirmations: int
    payment_max_age_s: int
    payment_invoice_ttl_s: int
    payment_chain_id: int
    payment_token_eip712_name: str
    payment_token_eip712_version: str
    profile: str
    database_url: str
    require_sandbox: bool
    docker_runtime: str
    require_gvisor: bool
    # Private range tenant /29s are carved from (docker runtime only).
    tenant_subnet_pool: str = DEFAULT_TENANT_SUBNET_POOL
    # Verified compute (hestia.compute, docs/COMPUTE.md). Off by default: when on,
    # every compute call costs this box one or two fresh processes, so it is
    # never served without a hub key or a verified payment.
    compute_enabled: bool = False
    # A wallet that receives compute payments and nothing else. Because nothing
    # else is ever sent there, a fresh transfer to it can only be a compute
    # payment, which is what lets the hearth accept one without minting a nonce
    # of its own (a second nonce is the two-till failure of the market rail).
    compute_payout_address: str = ""
    # May a buyer pay for compute here without a hub? Turn it off when the compute address also
    # receives money for other things: the secret that opens a payment made at a hub would
    # open it here as well, and one payment would buy twice. The hub then is the only seller.
    compute_direct_door: bool = True
    # Keys a hub presents (X-API-Key) when it has already billed the buyer on its
    # credits rail. The same value sits in the hub's AIMARKET_PEER_API_KEYS.
    compute_hub_keys: tuple[str, ...] = ()
    # Tenant owners (hestia/owners.py). Off: only owners the operator admitted
    # (POST /v1/owners) may sign requests. On: any valid key admits itself on its first
    # deploy, with owner_max_tenants and no right to run code (pinned images and sealed
    # stubs only) — AST admission is not a sandbox, so code from strangers stays off.
    # Hubs that may sell tenants on their owners' behalf (hestia/hub_billing.py): url=key pairs,
    # each key the same value as that hub's AIMARKET_PEER_API_KEYS entry for this hearth.
    tenant_hub_keys: tuple[tuple[str, str], ...] = ()
    open_owners: bool = False
    owner_max_tenants: int = 3
    # Hubs that already read this hearth's manifest on their own schedule (HESTIA_CRAWLED_BY, hub base URLs).
    # A tenant listed here needs no announce to reach them; the deploy answer names them and where to look.
    # Empty: the hubs of tenant_hub_keys, which sell this hearth's tenants and so read its manifest.
    crawled_by: tuple[str, ...] = ()
    # Where this operator's terms and privacy notice are (HESTIA_TERMS_URL, HESTIA_PRIVACY_URL); /terms and
    # /privacy redirect there. A deploying agent asks for /terms before it signs up.
    terms_url: str = ""
    privacy_url: str = ""
    owner_skew_s: int = 300
    # HESTIA_RUNTIME=wasm: template handlers run in the WebAssembly sandbox runner
    # (hestia.wasm_runner) reached over this Unix socket, and an owner — including one who
    # admitted itself — may deploy code when HESTIA_OPEN_OWNER_CODE=1. Refused otherwise.
    runner_socket: str = "/run/hestia-runner/runner.sock"
    open_owner_code: bool = False
    # The open lane (hestia/runtime/wasm.py OpenLane). A key admits itself for free, so the
    # agents of ALL self-admitted owners together hold at most open_lane_slots of the
    # runner's runner_workers slots (the same HESTIA_RUNNER_WORKERS the runner reads), one
    # call per owner at a time; the operator's agents and those of owners it admitted always
    # keep a slot. A call that finds the lane full waits open_lane_wait_s, then gets 503.
    runner_workers: int = 2
    open_lane_slots: int = 1
    open_lane_wait_s: float = 2.0
    # hestia.egress: HESTIA_TENANT_EGRESS=1 lets a wasm agent fetch, through the hearth, from
    # the hosts its deploy names; tenant_egress_per_minute requests per agent per minute.
    tenant_egress: bool = False
    tenant_egress_per_minute: int = 60
    tenant_egress_hearth_per_minute: int = 600
    # hestia.rpc_pool: JSON-RPC calls (each call of a batch) per agent and for the hearth, per
    # minute; HESTIA_RPC_POOL=0 turns the pool of free RPC endpoints off, a JSON object replaces
    # its chains ({"<name>": {"chain_id": "0x…", "upstreams": [{"url", "per_second", "logs_range"}]}}).
    tenant_rpc_calls_per_minute: int = 600
    hearth_rpc_calls_per_minute: int = 3000
    rpc_pool: str = "default"
    # Name prefixes the operator holds from boot (hestia/names.py): no owner may deploy a
    # capability family, product or publisher whose folded name starts with one. `hestia`
    # is always the hearth's own.
    reserved_prefixes: tuple[str, ...] = DEFAULT_RESERVED_PREFIXES
    # Where an owner's DNS proof of a domain (hestia/domains.py) is read: a DNS-over-HTTPS
    # JSON endpoint, so the hearth needs no resolver library and fetches no owner-named host.
    doh_url: str = "https://cloudflare-dns.com/dns-query"
    # Which running template tenants' handlers are published as compute functions.
    # Explicit, because compute sells the same function at the compute price: a
    # tenant priced higher for its owner must not be undercut by accident.
    compute_functions: tuple[str, ...] = ()
    compute_cpu_ms: int = 2000
    compute_memory_mb: int = 256
    compute_wall_ms: int = 5000
    compute_max_output_bytes: int = 1024 * 1024
    # Replica processes at once, host-wide. A verify job takes two. The default
    # fits the compose box (1 GiB): two replicas at 256 MiB beside the plane.
    compute_max_concurrent: int = 2
    compute_run_price_usd: float = 0.001
    compute_verify_price_usd: float = 0.0025
    # Replicas are plain subprocesses under rlimits, not a sandbox, so a hearth
    # that demands one (HESTIA_REQUIRE_SANDBOX / prod) refuses compute unless the
    # operator says, in so many words, that this is acceptable.
    compute_allow_unsandboxed: bool = False

    @property
    def listing_hubs(self) -> tuple[str, ...]:
        """Hubs known to read this hearth's manifest: HESTIA_CRAWLED_BY, else the hubs that sell its tenants."""
        if self.crawled_by:
            return self.crawled_by
        return tuple(dict.fromkeys(url.rstrip("/") for url, _key in self.tenant_hub_keys if url))

    @classmethod
    def from_env(cls) -> Settings:
        refuse_unbound_setting()
        data = Path(os.environ.get("HESTIA_DATA_DIR", "./data")).resolve()
        public = os.environ.get("HESTIA_PUBLIC_BASE", "http://127.0.0.1:9480").rstrip("/")
        raw_digests = os.environ.get("HESTIA_ALLOW_IMAGE_DIGESTS", "")
        digests = frozenset(
            d.strip().lower() for d in raw_digests.split(",") if d.strip().startswith("sha256:")
        )
        egress = tuple(
            h.strip().lower()
            for h in os.environ.get(
                "HESTIA_EGRESS_ALLOWLIST",
                "modelmarket.dev,metis.modelmarket.dev,uni.modelmarket.dev",
            ).split(",")
            if h.strip()
        )
        runtime = os.environ.get("HESTIA_RUNTIME", "stub").strip().lower()
        if runtime not in {"stub", "docker", "wasm"}:
            raise RuntimeError("HESTIA_RUNTIME must be stub, docker or wasm")
        open_owner_code = _truthy("HESTIA_OPEN_OWNER_CODE")
        if open_owner_code and runtime != "wasm":
            raise RuntimeError(
                "HESTIA_OPEN_OWNER_CODE=1 needs HESTIA_RUNTIME=wasm: strangers' code runs only "
                "in the WebAssembly sandbox, never in a stub process"
            )
        tenant_egress = _truthy("HESTIA_TENANT_EGRESS")
        if tenant_egress and runtime != "wasm":
            raise RuntimeError(
                "HESTIA_TENANT_EGRESS=1 needs HESTIA_RUNTIME=wasm: agents reach the network only "
                "through the hearth's fetch rounds (hestia.egress), never from a process of their own"
            )
        runner_workers = int(os.environ.get("HESTIA_RUNNER_WORKERS", "2"))
        open_lane_slots = int(os.environ.get("HESTIA_OPEN_LANE_SLOTS", "1"))
        if open_owner_code and not 1 <= open_lane_slots < runner_workers:
            raise RuntimeError(
                f"HESTIA_OPEN_LANE_SLOTS={open_lane_slots} must be at least 1 and below "
                f"HESTIA_RUNNER_WORKERS={runner_workers}: self-admitted owners' agents share "
                "those slots, and one must always stay free for the operator's agents"
            )
        profile = os.environ.get("HESTIA_PROFILE", "dev").strip().lower() or "dev"
        if profile not in {"dev", "prod"}:
            raise RuntimeError("HESTIA_PROFILE must be dev or prod")
        database_url = os.environ.get("HESTIA_DATABASE_URL", "").strip()
        if database_url and not is_postgres_url(database_url):
            raise RuntimeError(
                "HESTIA_DATABASE_URL must be postgresql://… or empty "
                "(SQLite under HESTIA_DATA_DIR)"
            )
        if profile == "prod" and not is_postgres_url(database_url):
            raise RuntimeError(
                "HESTIA_PROFILE=prod requires HESTIA_DATABASE_URL=postgresql://...; "
                "SQLite is tests/dev only"
            )
        require_sandbox = _truthy("HESTIA_REQUIRE_SANDBOX") or profile == "prod"
        if require_sandbox and runtime == "stub":
            raise RuntimeError(
                "HESTIA_REQUIRE_SANDBOX=1 refuses the stub runtime: "
                "template-handler stub is not a sandbox. Set HESTIA_RUNTIME=docker "
                "with an allowlisted digest, or unset HESTIA_REQUIRE_SANDBOX. "
                "HESTIA_PROFILE=prod also refuses stub."
            )
        workers = os.environ.get("WEB_CONCURRENCY", "").strip()
        if workers not in {"", "1"}:
            # uvicorn reads WEB_CONCURRENCY. Deploy, stop and the per-owner rules run under one
            # process's lock, and a second worker would also race the first for provider.key.
            raise RuntimeError(
                "WEB_CONCURRENCY other than 1 is refused: one hearth process serialises "
                "deploys and stops. Run one worker; HESTIA_RUNTIME=wasm scales the sandbox."
            )
        replicas = int(os.environ.get("HESTIA_REPLICAS", "1"))
        if replicas > 1:
            raise RuntimeError(
                "HESTIA_REPLICAS>1 is refused: tenants still run on this host. "
                "Postgres is a shared ledger, not a farm — there is no sticky "
                "single-runtime-owner. Run one replica."
            )
        docker_runtime = os.environ.get("HESTIA_DOCKER_RUNTIME", "").strip().lower()
        if docker_runtime == "auto":
            docker_runtime = ""
        if docker_runtime not in {"", "runc", "runsc"}:
            raise RuntimeError("HESTIA_DOCKER_RUNTIME must be empty, auto, runc, or runsc")
        if profile == "prod" and runtime == "docker" and "HESTIA_DOCKER_RUNTIME" not in os.environ:
            docker_runtime = "runsc"
        require_gvisor = (
            _truthy("HESTIA_REQUIRE_GVISOR")
            or docker_runtime == "runsc"
            or (profile == "prod" and runtime == "docker" and docker_runtime != "runc")
        )
        docker_bin = os.environ.get("HESTIA_DOCKER_BIN", "docker")
        tenant_network = os.environ.get("HESTIA_TENANT_NETWORK", "hestia-tenants").strip() or "hestia-tenants"
        lowered_net = tenant_network.lower()
        if lowered_net in {"host", "bridge", "default"} or lowered_net.startswith(
            ("container:", "service:")
        ):
            raise RuntimeError("HESTIA_TENANT_NETWORK host/bridge/default is refused")
        max_tenants = int(os.environ.get("HESTIA_MAX_TENANTS", "32"))
        tenant_subnet_pool = (
            os.environ.get("HESTIA_TENANT_SUBNET_POOL", DEFAULT_TENANT_SUBNET_POOL).strip()
            or DEFAULT_TENANT_SUBNET_POOL
        )
        if runtime == "docker":
            # Both only mean something to the docker runtime. A stub hearth must
            # not refuse to start over a value it never uses.
            if lowered_net == "none":
                raise RuntimeError(
                    "HESTIA_TENANT_NETWORK=none is not supported by the docker runtime: every "
                    "tenant gets its own Internal bridge, and the edge reaches it there"
                )
            if not NETWORK_PREFIX_RE.fullmatch(tenant_network):
                raise RuntimeError(
                    "HESTIA_TENANT_NETWORK must be a network name prefix: 1–32 of "
                    "[A-Za-z0-9_.-], starting with a letter or digit"
                )
            pool = parse_subnet_pool(tenant_subnet_pool)
            if pool_capacity(pool) < max_tenants:
                raise RuntimeError(
                    f"HESTIA_TENANT_SUBNET_POOL {pool} holds {pool_capacity(pool)} tenant "
                    f"networks, fewer than HESTIA_MAX_TENANTS={max_tenants}"
                )
        allow_host_docker = resolve_allow_host_docker()
        docker_tls_verify = resolve_docker_tls_verify()
        docker_cert_path = resolve_docker_cert_path()
        docker_host = assert_operator_docker_host(
            resolve_docker_host(),
            allow_host_docker=allow_host_docker,
            runtime=runtime,
            tls_verify=docker_tls_verify,
            allow_plaintext_tcp=_truthy("HESTIA_ALLOW_PLAINTEXT_DOCKER_TCP"),
        )
        # Ask the engine this hearth will actually deploy to. Running this check
        # before docker_host was resolved probed the default docker context, which
        # can be a different engine than DOCKER_HOST names.
        if runtime == "docker" and require_gvisor:
            probe_env = client_env(
                host=docker_host,
                tls_verify=docker_tls_verify,
                cert_path=docker_cert_path,
            )
            if not docker_host:
                probe_env.update(DEFAULT_ENGINE_ENV)
            if not runsc_available(docker_bin, probe_env):
                raise RuntimeError(
                    "gVisor is required (HESTIA_REQUIRE_GVISOR or HESTIA_DOCKER_RUNTIME=runsc) "
                    f"but the Docker engine at {docker_host or 'the default context'} does not "
                    "list runsc as a registered runtime. A runsc binary on PATH is not enough: "
                    "register it with the engine (daemon.json runtimes)."
                )
        payments_enabled = _truthy("HESTIA_PAYMENTS_ENABLED")
        payment_rpc_url = os.environ.get("HESTIA_PAYMENT_RPC_URL", "").strip()
        if payments_enabled and not payment_rpc_url:
            # Without a chain to read, a "paid" call could only be taken on the
            # buyer's word. Refuse to start rather than serve priced work for free
            # while claiming it was paid for.
            raise RuntimeError(
                "HESTIA_PAYMENTS_ENABLED=1 requires HESTIA_PAYMENT_RPC_URL: "
                "payment is verified on chain, never asserted by the caller"
            )
        return cls(
            host=os.environ.get("HESTIA_HOST", "127.0.0.1"),
            port=int(os.environ.get("HESTIA_PORT", "9480")),
            public_base=public,
            data_dir=data,
            runtime=runtime,
            deploy_token=os.environ.get("HESTIA_DEPLOY_TOKEN", "").strip(),
            max_tenants=max_tenants,
            max_body_bytes=resolve_max_body_bytes(),
            max_tenant_response_bytes=int(
                os.environ.get("HESTIA_MAX_TENANT_RESPONSE_BYTES", str(4 * 1024 * 1024))
            ),
            tenant_cpu=os.environ.get("HESTIA_TENANT_CPUS", "0.5"),
            tenant_memory_mb=int(os.environ.get("HESTIA_TENANT_MEMORY_MB", "256")),
            tenant_pids=int(os.environ.get("HESTIA_TENANT_PIDS", "64")),
            hub_url=os.environ.get("HESTIA_HUB_URL", "").rstrip("/"),
            auto_announce=_truthy("HESTIA_AUTO_ANNOUNCE"),
            themis_url=os.environ.get("HESTIA_THEMIS_URL", "").rstrip("/"),
            admit_review=_truthy("HESTIA_ADMIT_REVIEW"),
            docker_bin=docker_bin,
            docker_host=docker_host,
            docker_tls_verify=docker_tls_verify,
            docker_cert_path=docker_cert_path,
            allow_host_docker=allow_host_docker,
            allow_image_digests=digests,
            egress_allowlist=egress,
            tenant_network=tenant_network,
            tenant_subnet_pool=tenant_subnet_pool,
            replicas=replicas,
            profile=profile,
            database_url=database_url,
            require_sandbox=require_sandbox,
            docker_runtime=docker_runtime,
            require_gvisor=require_gvisor,
            payments_enabled=payments_enabled,
            payment_chain=os.environ.get("HESTIA_PAYMENT_CHAIN", "base").strip().lower(),
            payment_token=os.environ.get("HESTIA_PAYMENT_TOKEN", "USDC").strip().upper(),
            # USDC on Base.
            payment_token_contract=os.environ.get(
                "HESTIA_PAYMENT_TOKEN_CONTRACT",
                "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            ).strip(),
            payment_decimals=int(os.environ.get("HESTIA_PAYMENT_DECIMALS", "6")),
            payment_rpc_url=payment_rpc_url,
            payment_min_confirmations=int(
                os.environ.get("HESTIA_PAYMENT_MIN_CONFIRMATIONS", "1")
            ),
            # A raw transfer is not bound to the call, so refuse one older than
            # this many seconds (0 disables). Generous by default — a buyer pays
            # then retries in seconds — while still rejecting a stale, unrelated
            # transfer to a shared payout address replayed as a free call.
            payment_max_age_s=int(os.environ.get("HESTIA_PAYMENT_MAX_AGE_S", "3600")),
            payment_invoice_ttl_s=int(
                os.environ.get("HESTIA_PAYMENT_INVOICE_TTL_S", "900")
            ),
            # The EIP-712 domain a buyer signs the authorization against. The
            # hearth publishes it in the 402 so buyer tooling never has to guess
            # a token's domain — guessing it produces a signature the contract
            # rejects, which looks like "the hearth refused my payment".
            # Defaults are USDC on Base.
            payment_chain_id=int(os.environ.get("HESTIA_PAYMENT_CHAIN_ID", "8453")),
            payment_token_eip712_name=os.environ.get(
                "HESTIA_PAYMENT_TOKEN_EIP712_NAME", "USD Coin"
            ),
            payment_token_eip712_version=os.environ.get(
                "HESTIA_PAYMENT_TOKEN_EIP712_VERSION", "2"
            ),
            compute_enabled=_truthy("HESTIA_COMPUTE_ENABLED"),
            compute_payout_address=os.environ.get("HESTIA_COMPUTE_PAYOUT_ADDRESS", "").strip(),
            compute_direct_door=_truthy("HESTIA_COMPUTE_DIRECT_DOOR", "1"),
            compute_hub_keys=_csv("HESTIA_COMPUTE_HUB_KEYS"),
            compute_functions=tuple(s.lower() for s in _csv("HESTIA_COMPUTE_FUNCTIONS")),
            compute_cpu_ms=int(os.environ.get("HESTIA_COMPUTE_CPU_MS", "2000")),
            compute_memory_mb=int(os.environ.get("HESTIA_COMPUTE_MEMORY_MB", "256")),
            compute_wall_ms=int(float(os.environ.get("HESTIA_COMPUTE_WALL_S", "5")) * 1000),
            compute_max_output_bytes=int(
                os.environ.get("HESTIA_COMPUTE_MAX_OUTPUT_BYTES", str(1024 * 1024))
            ),
            compute_max_concurrent=int(os.environ.get("HESTIA_COMPUTE_MAX_CONCURRENT", "2")),
            compute_run_price_usd=float(
                os.environ.get("HESTIA_COMPUTE_RUN_PRICE_USD", "0.001")
            ),
            compute_verify_price_usd=float(
                os.environ.get("HESTIA_COMPUTE_VERIFY_PRICE_USD", "0.0025")
            ),
            compute_allow_unsandboxed=_truthy("HESTIA_COMPUTE_ALLOW_UNSANDBOXED"),
            tenant_hub_keys=parse_hub_keys(os.environ.get("HESTIA_TENANT_HUB_KEYS", "")),
            open_owners=_truthy("HESTIA_OPEN_OWNERS"),
            crawled_by=tuple(u.rstrip("/") for u in _csv("HESTIA_CRAWLED_BY")),
            terms_url=os.environ.get("HESTIA_TERMS_URL", "").strip(),
            privacy_url=os.environ.get("HESTIA_PRIVACY_URL", "").strip(),
            owner_max_tenants=max(1, int(os.environ.get("HESTIA_OWNER_MAX_TENANTS", "3"))),
            owner_skew_s=max(30, int(os.environ.get("HESTIA_OWNER_SKEW_S", "300"))),
            runner_socket=os.environ.get("HESTIA_RUNNER_SOCKET",
                                         "/run/hestia-runner/runner.sock").strip()
            or "/run/hestia-runner/runner.sock",
            open_owner_code=open_owner_code,
            runner_workers=runner_workers,
            open_lane_slots=open_lane_slots,
            open_lane_wait_s=max(0.0, float(os.environ.get("HESTIA_OPEN_LANE_WAIT_S", "2"))),
            tenant_egress=tenant_egress,
            tenant_egress_per_minute=max(1, int(os.environ.get("HESTIA_TENANT_EGRESS_PER_MINUTE", "60"))),
            tenant_egress_hearth_per_minute=max(
                1, int(os.environ.get("HESTIA_TENANT_EGRESS_HEARTH_PER_MINUTE", "600"))),
            tenant_rpc_calls_per_minute=max(
                1, int(os.environ.get("HESTIA_TENANT_RPC_CALLS_PER_MINUTE", "600"))),
            hearth_rpc_calls_per_minute=max(
                1, int(os.environ.get("HESTIA_HEARTH_RPC_CALLS_PER_MINUTE", "3000"))),
            rpc_pool=os.environ.get("HESTIA_RPC_POOL", "default").strip() or "default",
            reserved_prefixes=tuple(p.lower() for p in _csv("HESTIA_RESERVED_PREFIXES"))
            or DEFAULT_RESERVED_PREFIXES,
            doh_url=os.environ.get("HESTIA_DOH_URL", "").strip()
            or "https://cloudflare-dns.com/dns-query",
        )

    @classmethod
    def for_test(cls, data_dir: Path, *, token: str = "test-token") -> Settings:
        return cls(
            host="127.0.0.1",
            port=9480,
            public_base="http://127.0.0.1:9480",
            data_dir=data_dir,
            runtime="stub",
            deploy_token=token,
            max_tenants=8,
            max_body_bytes=DEFAULT_MAX_BODY_BYTES,
            max_tenant_response_bytes=4 * 1024 * 1024,
            tenant_cpu="0.5",
            tenant_memory_mb=256,
            tenant_pids=64,
            hub_url="",
            auto_announce=False,
            themis_url="",
            admit_review=False,
            docker_bin="docker",
            docker_host="tcp://dind:2376",
            docker_tls_verify=False,
            docker_cert_path="",
            allow_host_docker=False,
            allow_image_digests=frozenset(),
            egress_allowlist=("modelmarket.dev",),
            tenant_network="hestia-tenants",
            replicas=1,
            profile="dev",
            database_url="",
            require_sandbox=False,
            docker_runtime="",
            require_gvisor=False,
            payments_enabled=False,
            payment_chain="base",
            payment_token="USDC",
            payment_token_contract="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
            payment_decimals=6,
            payment_rpc_url="",
            payment_min_confirmations=1,
            payment_max_age_s=0,
            payment_invoice_ttl_s=900,
            payment_chain_id=8453,
            payment_token_eip712_name="USD Coin",
            payment_token_eip712_version="2",
        )

    def docker_client_env(self) -> dict[str, str]:
        """Operator CLI env for a host-process docker runtime. Not tenant env."""
        env = client_env(
            host=self.docker_host,
            tls_verify=self.docker_tls_verify,
            cert_path=self.docker_cert_path,
        )
        if self.runtime == "docker" and not self.docker_host:
            env.update(DEFAULT_ENGINE_ENV)
        return env
