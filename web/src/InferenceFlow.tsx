import { useEffect, useState } from "react";
import {
  ArrowUpRight,
  Cpu,
  Database,
  Network,
  Sparkles,
  X,
} from "lucide-react";
import { Link } from "react-router-dom";
import { type DirectionPR, type optimizationStatistics } from "./optimization";
import { sourceNames } from "./types";
import "./inference-flow.css";

const stages = {
  startup: { label: "加载模型", description: "准备权重与运行环境", icon: Cpu },
  scheduling: { label: "请求排队", description: "接收请求，组成待执行的批次" },
  prefill: {
    label: "读懂输入",
    description: "Prefill · 并行处理输入，建立 KV 缓存",
  },
  decode: {
    label: "循环生成",
    description: "Decode · 逐 token 循环，直到结束",
  },
  output_return: {
    label: "返回结果",
    description: "流式返回 token，更新请求状态",
  },
  pd_transfer: {
    label: "搬运 KV 缓存",
    description: "P/D 分离部署时，交给 Decode 节点",
    icon: Network,
  },
  speculative: {
    label: "先猜，再验证",
    description: "推测解码 · 草稿 token 经验证后输出",
    icon: Sparkles,
  },
  resource_reclaim: {
    label: "释放资源，复用缓存",
    description: "资源回收与缓存保留",
    icon: Database,
  },
};
type Direction = ReturnType<
  typeof optimizationStatistics
>["directions"][number];
const mainStages = [
  "scheduling",
  "prefill",
  "decode",
  "output_return",
] as const;
const branchStages = ["startup", "pd_transfer", "speculative"] as const;

function FlowPR({ pr }: { pr: DirectionPR }) {
  const href = pr.hasEntry
    ? "/items/" + pr.item.id + "/" + encodeURIComponent(pr.workId)
    : "/runs/" + pr.item.id;
  const statuses = [
    pr.review === "pending" && "待核查",
    pr.review === "mixed" && "核查标记不一致",
    pr.analysisFailed && "分析失败",
    !pr.classificationConfirmed && "分类待核实",
    !pr.hasEntry && "待处理",
  ].filter(Boolean);
  return (
    <Link className="flow-pr" to={href}>
      <span className="flow-pr-meta">
        <strong>
          {sourceNames[pr.source]} #{pr.workId.split("#")[1]}
        </strong>
        <ArrowUpRight size={12} aria-hidden="true" />
      </span>
      <span className="flow-pr-title" title={pr.title}>
        {pr.title}
      </span>
      {statuses.length > 0 && <small>{statuses.join(" · ")}</small>}
    </Link>
  );
}

function StageIllustration({ stage }: { stage: (typeof mainStages)[number] }) {
  const drawings = {
    scheduling: (
      <>
        <rect x="10" y="8" width="28" height="19" rx="5" />
        <rect x="10" y="34" width="28" height="19" rx="5" />
        <path d="M17 15h13M17 21h8M17 41h13M17 47h8M43 18h12v26H43M55 31h13" />
        <rect
          x="72"
          y="7"
          width="47"
          height="48"
          rx="7"
          className="flow-art-fill"
        />
        <path d="M81 18h29M81 30h29M81 42h29" />
        <circle cx="87" cy="18" r="3" className="flow-art-solid" />
        <circle cx="101" cy="30" r="3" className="flow-art-solid" />
        <circle cx="92" cy="42" r="3" className="flow-art-solid" />
      </>
    ),
    prefill: (
      <>
        {[8, 36, 64, 92].map((x) => (
          <g key={x}>
            <rect
              x={x}
              y="6"
              width="22"
              height="17"
              rx="4"
              className="flow-art-fill"
            />
            <path d={"M" + (x + 11) + " 28v9"} />
          </g>
        ))}
        <rect x="7" y="41" width="108" height="15" rx="4" />
        <path d="M29 42v13M51 42v13M73 42v13M95 42v13" />
      </>
    ),
    decode: (
      <>
        <rect
          x="8"
          y="15"
          width="26"
          height="26"
          rx="5"
          className="flow-art-fill"
        />
        <path d="M14 12V7M22 12V7M30 12V7M14 44v5M22 44v5M30 44v5M37 28h13" />
        <rect
          x="55"
          y="18"
          width="17"
          height="19"
          rx="4"
          className="flow-art-solid"
        />
        <rect
          x="78"
          y="18"
          width="17"
          height="19"
          rx="4"
          className="flow-art-fill"
        />
        <rect
          x="101"
          y="18"
          width="17"
          height="19"
          rx="4"
          strokeDasharray="3 3"
        />
        <path d="M109 43c0 18-46 18-46 0m-4 5 4-5 4 5" />
      </>
    ),
    output_return: (
      <>
        <path d="M5 15h17M5 28h25M5 41h17M28 14l5 1-5 2" />
        <path
          d="M44 7h66a7 7 0 0 1 7 7v28a7 7 0 0 1-7 7H60L47 58V49h-3a7 7 0 0 1-7-7V14a7 7 0 0 1 7-7Z"
          className="flow-art-fill"
        />
        <path d="M49 20h48M49 30h34" />
        <path d="M89 28v9" className="flow-art-cursor" />
      </>
    ),
  };
  return (
    <svg className="flow-art" viewBox="0 0 128 64" aria-hidden="true">
      {drawings[stage]}
    </svg>
  );
}

function StagePRs({
  direction,
  onExpand,
}: {
  direction: Direction;
  onExpand: () => void;
}) {
  const [first] = direction.prs;
  return (
    <div className="flow-stage-prs">
      {first ? (
        <FlowPR pr={first} />
      ) : (
        <span className="flow-no-pr">当前范围暂无 PR</span>
      )}
      {direction.count > 1 && (
        <button
          className="flow-more-button"
          onClick={onExpand}
          aria-label={
            "查看" + direction.label + "的全部 " + direction.count + " 个 PR"
          }
          title={"查看全部 " + direction.count + " 个 PR"}
        >
          +{direction.count - 1}
        </button>
      )}
    </div>
  );
}

function FlowConnections() {
  return (
    <svg
      className="flow-connections"
      viewBox="0 0 1120 460"
      preserveAspectRatio="none"
      aria-hidden="true"
    >
      <defs>
        <marker
          id="flow-arrow"
          markerWidth="7"
          markerHeight="7"
          refX="6"
          refY="3.5"
          orient="auto"
        >
          <path d="M0 0 7 3.5 0 7Z" fill="#32806a" />
        </marker>
        <marker
          id="flow-branch-arrow"
          markerWidth="7"
          markerHeight="7"
          refX="6"
          refY="3.5"
          orient="auto"
        >
          <path d="M0 0 7 3.5 0 7Z" fill="#8b78af" />
        </marker>
        <marker
          id="flow-return-arrow"
          markerWidth="7"
          markerHeight="7"
          refX="6"
          refY="3.5"
          orient="auto"
        >
          <path d="M0 0 7 3.5 0 7Z" fill="#ae8950" />
        </marker>
      </defs>
      <path className="flow-main-path" d="M152 134V146" />
      <path className="flow-main-path" d="M216 205H348" />
      <path className="flow-main-path" d="M485 205H617" />
      <path className="flow-main-path" d="M754 205H886" />
      <path
        className="flow-moving-path"
        d="M216 205H335M485 205H604M754 205H873"
      />
      <g className="flow-wire-label">
        <text x="282" y="193">
          批次
        </text>
        <text x="551" y="193">
          KV 缓存
        </text>
        <text x="820" y="193">
          新 token
        </text>
      </g>
      <path className="flow-branch-path" d="M420 148V129H400V112" />
      <path className="flow-branch-path" d="M587 112V129H670V148" />
      <path className="flow-branch-path" d="M808 112V139H731V148" />
      <path className="flow-return-path" d="M1030 205H1090V407H824" />
      <path className="flow-return-path" d="M297 407H20V205H80" />
      <g className="flow-wire-label flow-return-label">
        <text x="1010" y="361">
          请求结束
        </text>
        <text x="217" y="390">
          资源 / 缓存复用
        </text>
      </g>
    </svg>
  );
}

export default function InferenceFlow({
  directions,
  hasReports,
  incomplete,
}: {
  directions: Direction[];
  hasReports: boolean;
  incomplete: boolean;
}) {
  const [expanded, setExpanded] = useState<string | null>(null);
  useEffect(() => {
    if (expanded) {
      document
        .getElementById("flow-expanded-prs")
        ?.scrollIntoView({ block: "nearest" });
    }
  }, [expanded]);
  const byKey = new Map(
    directions.map((direction) => [direction.key, direction]),
  );
  const unplaced = directions.filter(
    ({ key, count }) =>
      count > 0 &&
      (key === "unclassified" || key === "classification_conflict"),
  );
  const placed = directions.reduce(
    (total, direction) =>
      total + (direction.key in stages ? direction.count : 0),
    0,
  );
  const expandedDirection = directions.find(
    (direction) => direction.key === expanded,
  );
  const reclaim = byKey.get("resource_reclaim")!;
  return (
    <section className="inference-flow" aria-labelledby="inference-flow-title">
      <div className="flow-heading">
        <div>
          <h2 id="inference-flow-title">一次请求，怎样变成回答</h2>
        </div>
        <span className="flow-count">
          {hasReports ? placed + " 个 PR 已定位" : "等待接入报告"}
        </span>
      </div>
      <div className="flow-legend">
        <span>
          <i />
          请求主路径
        </span>
        <span>
          <i className="flow-legend-branch" />
          可选路径
        </span>
        <span>
          <i className="flow-legend-return" />
          结束与资源复用
        </span>
        <small className="flow-scroll-hint">左右滑动查看完整流程 →</small>
      </div>
      {incomplete && (
        <p className="flow-warning">
          部分报告读取失败，图中仅显示已读取的 PR。
        </p>
      )}
      <div
        className="flow-scroll"
        tabIndex={0}
        role="group"
        aria-label="推理流程图，可横向滚动"
      >
        <div className="flow-board">
          <FlowConnections />
          {branchStages.map((stage) => {
            const detail = stages[stage];
            const Icon = detail.icon;
            const direction = byKey.get(stage)!;
            return (
              <div
                className="flow-stage flow-support-stage"
                data-stage={stage}
                key={stage}
              >
                <div className="flow-support-title">
                  <Icon size={20} aria-hidden="true" />
                  <h3>{detail.label}</h3>
                  <span>{stage === "startup" ? "服务启动时" : "可选"}</span>
                </div>
                <p>{detail.description}</p>
                <StagePRs
                  direction={direction}
                  onExpand={() => setExpanded(stage)}
                />
              </div>
            );
          })}
          {mainStages.map((stage, index) => {
            const direction = byKey.get(stage)!;
            return (
              <div
                className="flow-stage flow-main-stage"
                data-stage={stage}
                key={stage}
              >
                <h3>
                  <span>{index + 1}</span>
                  {stages[stage].label}
                </h3>
                <StageIllustration stage={stage} />
                <p>{stages[stage].description}</p>
                <StagePRs
                  direction={direction}
                  onExpand={() => setExpanded(stage)}
                />
              </div>
            );
          })}
          <div
            className="flow-stage flow-reclaim"
            data-stage="resource_reclaim"
          >
            <div>
              <div className="flow-support-title">
                <Database size={24} aria-hidden="true" />
                <h3>{stages.resource_reclaim.label}</h3>
              </div>
              <p>请求结束后，为后续请求腾出空间</p>
            </div>
            <StagePRs
              direction={reclaim}
              onExpand={() => setExpanded("resource_reclaim")}
            />
          </div>
        </div>
      </div>
      {unplaced.map((direction) => (
        <button
          className="flow-unplaced"
          key={direction.key}
          onClick={() => setExpanded(direction.key)}
        >
          {direction.label} · {direction.count} 个 PR <ArrowUpRight size={12} />
        </button>
      ))}
      {expandedDirection && (
        <div
          id="flow-expanded-prs"
          className="flow-expanded"
          role="region"
          aria-label={expandedDirection.label + "的 PR"}
        >
          <div className="flow-heading">
            <h3>
              {expandedDirection.label} · {expandedDirection.count} 个 PR
            </h3>
            <button aria-label="收起 PR 列表" onClick={() => setExpanded(null)}>
              <X size={16} />
            </button>
          </div>
          <div className="flow-expanded-list">
            {expandedDirection.prs.map((pr) => (
              <FlowPR key={pr.workId} pr={pr} />
            ))}
          </div>
        </div>
      )}
    </section>
  );
}
