"""Run 队列抽象与 API/worker 执行解耦（P0-2）。

覆盖：
1. InProcessRunQueue 进程内往返；
2. RunService 队列模式：schedule 只投递唤醒信号、不创建本地执行任务，
   execute_now（worker 侧入口）完成整个 Run；
3. RedisStreamRunQueue（由 TEST_REDIS_URL 门控）：enqueue→consume→ACK 往返
   与 consumer group 幂等创建；
4. KafkaRunQueue（T-010）：工厂选择、enqueue 分区键、至少一次消费语义
   （执行后提交 offset），stub 注入免真实 broker；真实 broker 用例由
   TEST_KAFKA_BOOTSTRAP 门控。
"""

import asyncio
import json
import os

import pytest
import pytest_asyncio

from backend.app.schemas import MessageCreate, RunCreate, SessionCreate
from backend.app.services.run_service import RunService
from deepresearch_agent.harness import RunStatus, SourceMode, WorkflowMode
from deepresearch_agent.harness.budgets import BudgetLimits
from deepresearch_agent.persistence import Database
from deepresearch_agent.persistence.repositories import RunRepository, SessionRepository
from deepresearch_agent.queueing import (
    InProcessRunQueue,
    KafkaRunQueue,
    RedisStreamRunQueue,
    create_run_queue,
)

from fake_driver import CompletedFakeDriver

REDIS_URL = os.environ.get("TEST_REDIS_URL")
KAFKA_BOOTSTRAP = os.environ.get("TEST_KAFKA_BOOTSTRAP")


class RecordingQueue:
    def __init__(self):
        self.enqueued: list[str] = []

    async def enqueue(self, run_id: str) -> None:
        self.enqueued.append(run_id)

    async def close(self) -> None:
        return None


class FakeKafkaMessage:
    def __init__(self, value: str, topic: str = "dra-runs-queue", partition: int = 0, offset: int = 0):
        # 真实 aiokafka 的 value 是 bytes（消费侧必须解码）
        self.value = value.encode("utf-8") if isinstance(value, str) else value
        self.topic = topic
        self.partition = partition
        self.offset = offset


class FakeKafkaProducer:
    def __init__(self):
        self.started = False
        self.sent: list[tuple[str, str, str]] = []

    async def start(self):
        self.started = True

    async def send_and_wait(self, topic, value=None, key=None):
        # aiokafka 要求 value/key 为 bytes；str 会让真实 partitioner 崩溃
        if key is not None and not isinstance(key, (bytes, bytearray)):
            raise TypeError(f"key 必须是 bytes，收到 {type(key).__name__}")
        if value is not None and not isinstance(value, (bytes, bytearray)):
            raise TypeError(f"value 必须是 bytes，收到 {type(value).__name__}")
        self.sent.append((topic, value, key))

    async def stop(self):
        self.started = False


class FakeKafkaConsumer:
    def __init__(self, batches):
        self._batches = list(batches)
        self.commits: list[dict] = []
        self.started = False
        self.stopped = False

    async def start(self):
        self.started = True

    async def getmany(self, *, timeout_ms=0, max_records=None):
        return self._batches.pop(0) if self._batches else {}

    async def commit(self, records):
        self.commits.append(dict(records))

    async def stop(self):
        self.stopped = True


def _fake_tp(topic, partition):
    return (topic, partition)


@pytest_asyncio.fixture
async def database(tmp_path):
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'queue.db').as_posix()}")
    await db.create_schema()
    yield db
    await db.close()


async def create_queued_run(database):
    session = await SessionRepository(database).create(SessionCreate(title="queue"))
    _, run, _ = await RunRepository(database).create_for_user_message(
        MessageCreate(session_id=session.session_id, role="user", content="queue mode", client_message_id=f"client-{session.session_id}"),
        RunCreate(
            session_id=session.session_id, trigger_message_id="atomic",
            source_mode=SourceMode.GRAPHRAG, workflow_mode=WorkflowMode.DEEP_RESEARCH,
            config_snapshot={"min_evidence": 1}, budget=BudgetLimits().model_dump(),
        ),
    )
    return run


async def test_in_process_queue_roundtrip():
    queue = InProcessRunQueue()
    await queue.enqueue("run-1")
    generator = queue.consume()
    assert await asyncio.wait_for(anext(generator), timeout=2.0) == "run-1"
    await queue.close()


async def test_queue_mode_schedule_only_signals_and_worker_completes(database, tmp_path):
    run = await create_queued_run(database)
    queue = RecordingQueue()
    service = RunService(database, workflow_factory=lambda context, events=None: CompletedFakeDriver(context, events=events), artifact_root=tmp_path / "artifacts", queue=queue)
    # API 侧：schedule 只投递信号，不产生本地执行任务
    task = service.schedule(run.run_id)
    await asyncio.wait_for(task, timeout=5.0)
    assert queue.enqueued == [run.run_id]
    assert not service._tasks, "队列模式不应创建本地执行任务"
    # worker 侧：execute_now 消费信号后完成 Run
    context = await service.execute_now(run.run_id)
    assert context.status is RunStatus.COMPLETED
    persisted = await RunRepository(database).get(run.run_id)
    assert persisted.status == "completed"


async def test_local_mode_without_queue_keeps_inprocess_scheduling(database, tmp_path):
    run = await create_queued_run(database)
    service = RunService(database, workflow_factory=lambda context, events=None: CompletedFakeDriver(context, events=events), artifact_root=tmp_path / "artifacts")
    task = service.schedule(run.run_id)
    await asyncio.wait_for(task, timeout=10.0)
    assert service.queue is None
    persisted = await RunRepository(database).get(run.run_id)
    assert persisted.status == "completed"


# ---------- BC-02：API 只请求，worker 确认；取消优先 ----------

def _queue_service(database, tmp_path, queue):
    return RunService(
        database,
        workflow_factory=lambda context, events=None: CompletedFakeDriver(context, events=events),
        artifact_root=tmp_path / "artifacts", queue=queue,
    )


async def test_queue_pause_is_requested_then_confirmed_by_worker(database, tmp_path):
    run = await create_queued_run(database)
    queue = RecordingQueue()
    api = _queue_service(database, tmp_path, queue)
    worker = RunService(
        database,
        workflow_factory=lambda context, events=None: CompletedFakeDriver(context, events=events),
        artifact_root=tmp_path / "worker-artifacts",
    )

    assert await api.pause(run.run_id) is True
    persisted = await RunRepository(database).get(run.run_id)
    # API 实例没有确认 paused：执行权不在它手里
    assert persisted.status == "pausing"
    assert json.loads(persisted.config_snapshot_json)["pause_requested"] is True
    assert queue.enqueued == [run.run_id]

    context = await worker.execute_now(run.run_id)
    assert context.status is RunStatus.PAUSED
    persisted = await RunRepository(database).get(run.run_id)
    snapshot = json.loads(persisted.config_snapshot_json)
    assert persisted.status == "paused"
    assert snapshot["pause_requested"] is False
    # 安全续跑阶段随 Run 行持久化（不是只存在 checkpoint 内存里）
    assert snapshot["pause_resume_status"] == "planning"

    # 暂停后恢复：同一 worker 从 planning 继续并完成
    assert await api.resume(run.run_id) is True
    resumed = await worker.execute_now(run.run_id)
    assert resumed.status is RunStatus.COMPLETED
    assert (await RunRepository(database).get(run.run_id)).status == "completed"


async def test_duplicate_wake_signal_does_not_auto_resume_paused_run(database, tmp_path):
    run = await create_queued_run(database)
    queue = RecordingQueue()
    api = _queue_service(database, tmp_path, queue)
    worker = RunService(
        database,
        workflow_factory=lambda context, events=None: CompletedFakeDriver(context, events=events),
        artifact_root=tmp_path / "worker-artifacts",
    )
    assert await api.pause(run.run_id) is True
    assert (await worker.execute_now(run.run_id)).status is RunStatus.PAUSED
    # 原始 schedule 信号 + pause 唤醒信号的重复投递：没有显式 resume 不得续跑
    context = await worker.execute_now(run.run_id)
    assert context.status is RunStatus.PAUSED
    assert (await RunRepository(database).get(run.run_id)).status == "paused"

    assert await api.resume(run.run_id) is True
    assert (await worker.execute_now(run.run_id)).status is RunStatus.COMPLETED


async def test_queue_pause_does_not_finalize_while_remote_worker_holds_lease(database, tmp_path):
    run = await create_queued_run(database)
    queue = RecordingQueue()
    api = _queue_service(database, tmp_path, queue)
    runs = RunRepository(database)
    assert await runs.acquire_lease(run.run_id, "remote-worker", ttl_seconds=60)

    assert await api.pause(run.run_id) is True
    persisted = await runs.get(run.run_id)
    assert persisted.status == "pausing", "API 不得在远端持有租约时本地确认 paused"
    assert queue.enqueued == [], "已有 worker 执行时不应重复投递唤醒信号"


async def test_cancel_wins_over_pause_and_remote_worker_confirms(database, tmp_path):
    run = await create_queued_run(database)
    queue = RecordingQueue()
    api = _queue_service(database, tmp_path, queue)
    worker = RunService(
        database,
        workflow_factory=lambda context, events=None: CompletedFakeDriver(context, events=events),
        artifact_root=tmp_path / "worker-artifacts",
    )
    runs = RunRepository(database)
    assert await runs.acquire_lease(run.run_id, "remote-worker", ttl_seconds=60)

    assert await api.pause(run.run_id) is True
    assert await api.cancel(run.run_id) is True
    persisted = await runs.get(run.run_id)
    # 取消只登记请求，不覆盖 pause 的可见状态；worker 确认后落 cancelled
    assert persisted.status == "pausing" and bool(persisted.cancellation_requested)

    assert await runs.release_lease(run.run_id, "remote-worker")
    context = await worker.execute_now(run.run_id)
    assert context.status is RunStatus.CANCELLED
    assert (await runs.get(run.run_id)).status == "cancelled"


async def test_queue_cancel_of_queued_run_finalizes_without_worker(database, tmp_path):
    run = await create_queued_run(database)
    api = _queue_service(database, tmp_path, RecordingQueue())
    assert await api.cancel(run.run_id) is True
    assert (await RunRepository(database).get(run.run_id)).status == "cancelled"


async def test_cancel_paused_run_without_lease_finalizes(database, tmp_path):
    run = await create_queued_run(database)
    api = _queue_service(database, tmp_path, RecordingQueue())
    worker = RunService(
        database,
        workflow_factory=lambda context, events=None: CompletedFakeDriver(context, events=events),
        artifact_root=tmp_path / "worker-artifacts",
    )
    assert await api.pause(run.run_id) is True
    assert (await worker.execute_now(run.run_id)).status is RunStatus.PAUSED
    assert await api.cancel(run.run_id) is True
    assert (await RunRepository(database).get(run.run_id)).status == "cancelled"


async def test_cancel_at_pause_boundary_is_arbitrated_at_lease_release(database, tmp_path):
    """取消在 worker 检查暂停后、释放租约前到达：释放事务必须落 cancelled。"""
    run = await create_queued_run(database)
    runs = RunRepository(database)
    assert await runs.acquire_lease(run.run_id, "boundary-worker", ttl_seconds=60)
    assert await runs.update_status(run.run_id, status="paused", current_stage="planning")
    assert await runs.request_cancel(run.run_id)
    assert await runs.release_lease_and_cancel_paused(run.run_id, "boundary-worker") is True
    persisted = await runs.get(run.run_id)
    assert persisted.status == "cancelled" and persisted.lease_owner is None


async def test_cancel_if_unowned_refuses_while_worker_holds_lease(database, tmp_path):
    """条件 UPDATE：租约仍被持有时 API 不得原子落 cancelled。"""
    run = await create_queued_run(database)
    runs = RunRepository(database)
    assert await runs.acquire_lease(run.run_id, "live-worker", ttl_seconds=60)
    assert await runs.cancel_if_unowned(run.run_id) is False
    persisted = await runs.get(run.run_id)
    assert persisted.status != "cancelled" and persisted.lease_owner == "live-worker"


@pytest.mark.parametrize("status", ["executing", "needs_user_input", "paused", "interrupted"])
@pytest.mark.parametrize("ttl", [-1, None])
async def test_rel04_scan_cancels_expired_pending_run_without_requeue(database, tmp_path, status, ttl):
    from sqlalchemy import update
    from deepresearch_agent.persistence.models import RunModel
    from deepresearch_agent.persistence.repositories import CheckpointRepository

    run = await create_queued_run(database)
    service = _queue_service(database, tmp_path, RecordingQueue())
    assert await service.runs.acquire_lease(run.run_id, "lost-worker", ttl_seconds=ttl or -1)
    await service.runs.update_status(run.run_id, status=status, current_stage=status)
    async with database.transaction() as session:
        values = {"cancellation_requested": 1}
        if ttl is None:
            values["lease_expires_at"] = None
        await session.execute(update(RunModel).where(RunModel.run_id == run.run_id).values(**values))
    observed = []

    async def received(event):
        current = await service.runs.get(run.run_id)
        assert current.status == "cancelled" and current.lease_owner is None
        observed.append(event.event_type)

    service.event_bus.subscribe(run.run_id, received)
    assert await service.recover_expired() == []
    assert await service.recover_expired() == []
    assert observed == ["run.cancelled"]
    assert [event.event_type for event in await service.events.list_after(run.run_id)] == ["run.queued", "run.cancelled"]
    checkpoint = await CheckpointRepository(database).latest(run.run_id)
    assert checkpoint.stage == "cancelled"
    assert json.loads(checkpoint.state_json)["status"] == "cancelled"


async def test_rel04_interrupted_live_owner_retains_lease_until_crash(database, tmp_path):
    from sqlalchemy import update
    from deepresearch_agent.persistence.models import RunModel

    run = await create_queued_run(database)
    service = _queue_service(database, tmp_path, RecordingQueue())
    await service.runs.update_status(run.run_id, status="interrupted", current_stage="interrupted")
    assert await service.runs.acquire_lease(run.run_id, "live-owner")
    assert await service.cancel(run.run_id)
    assert await service.recover_expired() == []
    current = await service.runs.get(run.run_id)
    assert current.status == "interrupted" and current.lease_owner == "live-owner" and current.cancellation_requested
    assert not await service.resume(run.run_id)
    async with database.transaction() as session:
        await session.execute(update(RunModel).where(RunModel.run_id == run.run_id).values(lease_expires_at=None))
    assert await service.recover_expired() == []
    current = await service.runs.get(run.run_id)
    assert current.status == "cancelled" and current.lease_owner is None
    events = await service.events.list_after(run.run_id)
    assert sum(event.event_type == "run.cancelled" for event in events) == 1


async def test_rel04_cancel_checkpoint_failure_rolls_back_without_broadcast(database, tmp_path, monkeypatch):
    from deepresearch_agent.persistence.repositories import CheckpointRepository

    run = await create_queued_run(database)
    service = _queue_service(database, tmp_path, RecordingQueue())
    events = []
    service.event_bus.subscribe(run.run_id, events.append)
    save = CheckpointRepository.save_in_transaction

    async def fail_after_checkpoint(*args):
        await save(*args)
        raise RuntimeError("crash before commit")

    with monkeypatch.context() as patch:
        patch.setattr(CheckpointRepository, "save_in_transaction", staticmethod(fail_after_checkpoint))
        with pytest.raises(RuntimeError, match="before commit"):
            await service.cancel(run.run_id)
    current = await service.runs.get(run.run_id)
    assert current.status == "queued" and not current.cancellation_requested
    assert not events and await CheckpointRepository(database).latest(run.run_id) is None
    assert await service.cancel(run.run_id)
    assert [event.event_type for event in events] == ["run.cancelled"]
    assert sum(row.event_type == "run.cancelled" for row in await service.events.list_after(run.run_id)) == 1


@pytest.mark.parametrize("race", ["terminal", "scan", "renew", "takeover_then_expire"])
async def test_rel04_cas3_loser_reads_current_owner_before_retry(database, tmp_path, monkeypatch, race):
    run = await create_queued_run(database)
    service = _queue_service(database, tmp_path, RecordingQueue())
    runs = service.runs
    assert await runs.acquire_lease(run.run_id, "first", ttl_seconds=-1)
    original = runs._cancel_observed
    owners = []

    async def lose_once(observed, **kwargs):
        owners.append(observed.lease_owner)
        if len(owners) == 1:
            if race == "terminal":
                await runs.update_status(run.run_id, status="failed")
            elif race == "scan":
                assert await runs.mark_expired_leases_interrupted() == [run.run_id]
            elif race == "renew":
                assert await runs.acquire_lease(run.run_id, "first")
            else:
                assert await runs.acquire_lease(run.run_id, "next", ttl_seconds=-1)
        return await original(observed, **kwargs)

    monkeypatch.setattr(runs, "_cancel_observed", lose_once)
    assert (await service.cancel(run.run_id)) == (race != "terminal")
    current = await runs.get(run.run_id)
    events = await service.events.list_after(run.run_id)
    if race in {"terminal", "renew"}:
        assert owners == ["first"]
        assert current.lease_owner == "first"
        assert current.status == ("failed" if race == "terminal" else "queued")
        assert bool(current.cancellation_requested) == (race == "renew")
        assert not any(event.event_type == "run.cancelled" for event in events)
    else:
        assert owners == ["first", None if race == "scan" else "next"]
        assert current.status == "cancelled" and current.lease_owner is None
        assert sum(event.event_type == "run.cancelled" for event in events) == 1


async def test_release_does_not_clear_replacement_worker_lease(database, tmp_path):
    """owner fencing：旧 worker 释放时必须带 lease_owner==owner 条件。"""
    run = await create_queued_run(database)
    runs = RunRepository(database)
    assert await runs.acquire_lease(run.run_id, "old-worker", ttl_seconds=-1)  # 已过期
    assert await runs.acquire_lease(run.run_id, "new-worker", ttl_seconds=60)
    assert await runs.release_lease_and_cancel_paused(run.run_id, "old-worker") is False
    persisted = await runs.get(run.run_id)
    assert persisted.lease_owner == "new-worker", "旧 worker 不得清掉接管者的租约"


async def test_interrupted_pausing_run_is_recovered_and_confirms_pause(database, tmp_path):
    """worker 在 pause 确认前死亡：租约过期 → interrupted → 新 worker 重新确认 pause。"""
    from deepresearch_agent.harness.recovery import RecoveryManager

    session = await SessionRepository(database).create(SessionCreate(title="pausing-recovery"))
    _, run, _ = await RunRepository(database).create_for_user_message(
        MessageCreate(session_id=session.session_id, role="user", content="recovery", client_message_id="recovery-1"),
        RunCreate(
            session_id=session.session_id, trigger_message_id="atomic",
            source_mode=SourceMode.GRAPHRAG, workflow_mode=WorkflowMode.PLAN_EXECUTE_REPORT,
            config_snapshot={"min_evidence": 1}, budget=BudgetLimits().model_dump(),
        ),
    )
    runs = RunRepository(database)
    api = _queue_service(database, tmp_path, RecordingQueue())
    worker = RunService(
        database,
        workflow_factory=lambda context, events=None: CompletedFakeDriver(context, events=events),
        artifact_root=tmp_path / "worker-artifacts",
    )
    # 死掉的 worker 留下已过期租约
    assert await runs.acquire_lease(run.run_id, "dead-worker", ttl_seconds=-1)
    assert await api.pause(run.run_id) is True
    assert (await runs.get(run.run_id)).status == "pausing"

    recovered = await RecoveryManager(runs).scan(auto_resume=True)
    assert recovered == [run.run_id]
    assert (await runs.get(run.run_id)).status == "interrupted"

    context = await worker.execute_now(run.run_id)
    assert context.status is RunStatus.PAUSED
    snapshot = json.loads((await runs.get(run.run_id)).config_snapshot_json)
    assert snapshot["pause_requested"] is False
    assert snapshot["pause_resume_status"]


@pytest.mark.skipif(not REDIS_URL, reason="set TEST_REDIS_URL to verify the Redis Streams queue")
async def test_redis_stream_queue_roundtrip():
    queue = RedisStreamRunQueue.from_url(REDIS_URL, consumer_name="pytest-consumer")
    await queue.enqueue("run-redis-1")
    generator = queue.consume()
    assert await asyncio.wait_for(anext(generator), timeout=10.0) == "run-redis-1"
    # 组创建幂等：二次 consume 不抛 BUSYGROUP
    await queue.ensure_group()
    await queue.close()


# ---------- T-010：Kafka 可选传输层（stub 注入，无需真实 broker） ----------


def test_factory_selects_kafka_over_redis_then_inprocess(monkeypatch):
    # 分支选择测试：stub 掉 Kafka 构造器，不要求本地安装 aiokafka
    sentinel = object()
    monkeypatch.setattr(
        KafkaRunQueue, "from_bootstrap", classmethod(lambda cls, *args, **kwargs: sentinel),
    )
    kafka = create_run_queue("redis://fallback", kafka_bootstrap="kafka:9092")
    redis = create_run_queue("redis://x")
    in_process = create_run_queue("")
    assert kafka is sentinel
    assert isinstance(redis, RedisStreamRunQueue)
    assert isinstance(in_process, InProcessRunQueue)


async def test_kafka_enqueue_keys_by_run_id_and_starts_lazily():
    producer = FakeKafkaProducer()
    consumer = FakeKafkaConsumer([])
    queue = KafkaRunQueue(producer, consumer, tp_factory=_fake_tp)
    assert not producer.started  # 懒启动：构造不触达 broker
    await queue.enqueue("run-k-1")
    assert producer.started
    assert producer.sent == [("dra-runs-queue", b"run-k-1", b"run-k-1")]


async def test_kafka_consume_with_ack_commits_only_after_ack():
    message = FakeKafkaMessage("run-k-2", partition=0, offset=4)
    consumer = FakeKafkaConsumer([{("dra-runs-queue", 0): [message]}])
    queue = KafkaRunQueue(FakeKafkaProducer(), consumer, tp_factory=_fake_tp, offset_factory=lambda o: o)
    generator = queue.consume_with_ack()
    run_id, ack = await asyncio.wait_for(anext(generator), timeout=2.0)
    assert run_id == "run-k-2"
    # 至少一次语义：执行完成（调用 ack）前不提交 offset
    assert consumer.commits == []
    await ack()
    assert consumer.commits == [{("dra-runs-queue", 0): 5}]


async def test_kafka_ack_out_of_order_waits_for_watermark():
    """乱序完成时按分区水位线单调提交：ack(5) 先完成不越位,ack(4) 补齐后一次推进。"""
    m4 = FakeKafkaMessage("run-a", partition=0, offset=4)
    m5 = FakeKafkaMessage("run-b", partition=0, offset=5)
    consumer = FakeKafkaConsumer([{("dra-runs-queue", 0): [m4, m5]}])
    queue = KafkaRunQueue(FakeKafkaProducer(), consumer, tp_factory=_fake_tp, offset_factory=lambda o: o)
    generator = queue.consume_with_ack()
    run_a, ack4 = await asyncio.wait_for(anext(generator), timeout=2.0)
    run_b, ack5 = await asyncio.wait_for(anext(generator), timeout=2.0)
    assert (run_a, run_b) == ("run-a", "run-b")
    # 交付顺序为 [m4, m5],此处刻意先完成高位 ack5,验证不越位提交
    await ack5()
    assert consumer.commits == [], "水位线未到 4,不得提交 5"
    await ack4()
    assert consumer.commits == [{("dra-runs-queue", 0): 6}]


async def test_kafka_rebalance_ignores_stale_ack_and_rebases_after_redelivery():
    """rebalance 竞态：撤销后旧任务的 ack 即使在新会话重建水位线后才调用，
    也必须被代次检查忽略；重投消息的新 ack 正常提交。"""
    message = FakeKafkaMessage("run-c", partition=0, offset=4)
    consumer = FakeKafkaConsumer([{("dra-runs-queue", 0): [message]}])
    queue = KafkaRunQueue(FakeKafkaProducer(), consumer, tp_factory=_fake_tp, offset_factory=lambda o: o)
    generator = queue.consume_with_ack()
    run_id, stale_ack = await asyncio.wait_for(anext(generator), timeout=2.0)
    assert run_id == "run-c"
    # 模拟 rebalance：分区撤销（代次 +1，水位线丢弃），随后同消息重投
    await queue._rebalance_listener.on_partitions_revoked([message])
    redelivered = FakeKafkaMessage("run-c", partition=0, offset=4)
    consumer._batches.append({("dra-runs-queue", 0): [redelivered]})
    run_id2, fresh_ack = await asyncio.wait_for(anext(generator), timeout=2.0)
    assert run_id2 == "run-c"
    # 旧代次 ack 在新会话水位线重建之后才调用——不得越权提交
    await stale_ack()
    assert consumer.commits == [], "过期代次的 ack 不得推进新会话水位线"
    await fresh_ack()
    assert consumer.commits == [{("dra-runs-queue", 0): 5}]


async def test_kafka_ack_rechecks_generation_under_commit_lock():
    """TOCTOU：ack 通过锁外快路径检查后在 _commit_lock 上等待，
    等锁期间发生 rebalance，拿到锁后锁内代次校验必须拦下这次提交。"""
    message = FakeKafkaMessage("run-d", partition=0, offset=4)
    consumer = FakeKafkaConsumer([{("dra-runs-queue", 0): [message]}])
    queue = KafkaRunQueue(FakeKafkaProducer(), consumer, tp_factory=_fake_tp, offset_factory=lambda o: o)
    generator = queue.consume_with_ack()
    run_id, ack = await asyncio.wait_for(anext(generator), timeout=2.0)
    assert run_id == "run-d"
    # 占住提交锁，让 ack 启动并阻塞在锁上
    await queue._commit_lock.acquire()
    ack_task = asyncio.create_task(ack())
    await asyncio.sleep(0)  # 让 ack 运行至等锁位置
    assert not ack_task.done()
    # ack 等锁期间发生 rebalance：代次递增、水位线清空
    await queue._rebalance_listener.on_partitions_revoked([message])
    queue._commit_lock.release()
    await asyncio.wait_for(ack_task, timeout=2.0)
    assert consumer.commits == [], "等锁期间 rebalance 后，锁内校验必须忽略本次 ack"


async def test_kafka_consume_plain_rejected():
    queue = KafkaRunQueue(FakeKafkaProducer(), FakeKafkaConsumer([]), tp_factory=_fake_tp)
    with pytest.raises(NotImplementedError):
        queue.consume()


async def test_kafka_close_without_start_is_noop():
    producer = FakeKafkaProducer()
    consumer = FakeKafkaConsumer([])
    queue = KafkaRunQueue(producer, consumer, tp_factory=_fake_tp)
    await queue.close()
    assert not producer.started and not consumer.started and not consumer.stopped


async def test_kafka_close_stops_producer_then_consumer():
    producer = FakeKafkaProducer()
    consumer = FakeKafkaConsumer([])
    queue = KafkaRunQueue(producer, consumer, tp_factory=_fake_tp)
    await queue.enqueue("run-k-3")
    await queue.close()
    assert not producer.started and consumer.stopped


@pytest.mark.skipif(not KAFKA_BOOTSTRAP, reason="set TEST_KAFKA_BOOTSTRAP to verify the Kafka queue")
async def test_kafka_queue_roundtrip():
    queue = KafkaRunQueue.from_bootstrap(KAFKA_BOOTSTRAP, client_id="pytest-consumer")
    await queue.enqueue("run-kafka-real")
    generator = queue.consume_with_ack()
    run_id, ack = await asyncio.wait_for(anext(generator), timeout=30.0)
    assert run_id == "run-kafka-real"
    await ack()
    await queue.close()


def test_kafka_consumer_subscribes_topic():
    """回归防线：aiokafka consumer 必须带 topic 订阅，否则 getmany 永远无数据
    （真实 broker 才会暴露；stub 测试无法覆盖）。"""
    import inspect

    from deepresearch_agent import queueing as queueing_mod

    source = inspect.getsource(queueing_mod.KafkaRunQueue.from_bootstrap)
    assert "AIOKafkaConsumer(" in source
    consumer_call = source[source.index("AIOKafkaConsumer("):]
    # 第一个位置参数应为 topic（订阅），而非仅 keyword 参数
    first_arg = consumer_call.split("(", 1)[1].split(",")[0].split(")")[0].strip()
    assert first_arg == "topic", f"consumer 首个位置参数应为 topic（订阅），当前为 {first_arg!r}"
    # aiokafka 默认 auto_offset_reset=latest：consumer 启动前的信号会被跳过，
    # 与"至少一次 + 执行后提交 offset"语义冲突（真实 broker 才暴露）
    assert "auto_offset_reset" in source and "earliest" in source, \
        "consumer 必须显式 auto_offset_reset=earliest（否则丢入队前的信号）"
