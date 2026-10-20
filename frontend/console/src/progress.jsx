import React from "react";
import { createRoot } from "react-dom/client";
import { PROJECT_PROGRESS } from "./projectProgress";
import "./progress.css";

const STATUS_META = {
  completed: { label: "已完成", tone: "done" },
  in_progress: { label: "进行中", tone: "active" },
  todo: { label: "待补强", tone: "todo" },
};

// 按完成、进行中和待补强状态划分进展步骤。
function groupSteps(steps) {
  return {
    completed: steps.filter((item) => item.status === "completed"),
    in_progress: steps.filter((item) => item.status === "in_progress"),
    todo: steps.filter((item) => item.status === "todo"),
  };
}

// 计算已完成步骤占总步骤数的整数百分比。
function completionRate(steps) {
  if (!steps.length) {
    return 0;
  }
  return Math.round((steps.filter((item) => item.status === "completed").length / steps.length) * 100);
}

// 优先选择进行中的步骤，其次选择待办或首个步骤。
function currentStep(steps) {
  return steps.find((item) => item.status === "in_progress") || steps.find((item) => item.status === "todo") || steps[0];
}

// 根据项目进展数据展示完成率、验证证据和阶段分组。
function ProgressPage() {
  const progress = PROJECT_PROGRESS;
  const groups = groupSteps(progress.steps);
  const rate = completionRate(progress.steps);
  const activeStep = currentStep(progress.steps);
  const latestVerification = progress.latestVerification[0];

  return (
    <main className="progress-shell">
      <header className="progress-hero">
        <nav className="progress-nav" aria-label="页面导航">
          <a href="/console/">返回主控制台</a>
          <span>{progress.updatedAt}</span>
        </nav>
        <div className="hero-grid">
          <section>
            <p className="eyebrow">CodeAgent Progress</p>
            <h1>{progress.title}</h1>
            <p className="hero-copy">{progress.longTermGoal}</p>
            <div className="hero-tags">
              <span>当前状态：{progress.status}</span>
              <span>当前阶段：{progress.currentPhase}</span>
            </div>
          </section>
          <aside className="progress-meter" aria-label="整体完成率">
            <div className="meter-ring" style={{ "--rate": `${rate}%` }}>
              <strong>{rate}%</strong>
              <span>完成率</span>
            </div>
            <p>{activeStep ? `当前推进：${activeStep.title}` : "暂无当前阶段"}</p>
          </aside>
        </div>
      </header>

      <section className="summary-strip" aria-label="项目概览">
        <article>
          <span>长期目标</span>
          <strong>{progress.longTermGoal}</strong>
        </article>
        <article>
          <span>当前状态</span>
          <strong>{progress.status}</strong>
        </article>
        <article>
          <span>最近验证结果</span>
          <strong>{latestVerification ? `${latestVerification.command} -> ${latestVerification.result}` : "暂无验证记录"}</strong>
        </article>
        <article>
          <span>整体完成率</span>
          <strong>
            {groups.completed.length}/{progress.steps.length}，{rate}%
          </strong>
        </article>
      </section>

      <section className="evidence-section" aria-label="证据区">
        <div className="section-heading">
          <p className="eyebrow">Evidence</p>
          <h2>证据区</h2>
        </div>
        <div className="verification-band">
          {progress.latestVerification.map((item) => (
            <article className="verification-item" key={item.command}>
              <span>{item.command}</span>
              <strong>{item.result}</strong>
              <small>{item.updatedAt}</small>
            </article>
          ))}
        </div>
      </section>

      <section className="update-guide" aria-label="进度更新方式">
        <div>
          <p className="eyebrow">Update Rule</p>
          <h2>每完成一步怎么更新</h2>
        </div>
        <ol>
          {progress.updateGuide.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ol>
      </section>

      <section className="next-steps" aria-label="下一步">
        <div className="section-heading">
          <p className="eyebrow">Next</p>
          <h2>下一步</h2>
        </div>
        <div className="next-step-grid">
          {progress.nextSteps.map((item) => (
            <article className="next-step-card" key={item.title}>
              <div className="card-topline">
                <span>{item.owner}</span>
              </div>
              <h3>{item.title}</h3>
              <p>{item.summary}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="status-board" aria-label="项目进展分组">
        {Object.entries(groups).map(([status, items]) => (
          <section className="status-column" key={status}>
            <div className="column-heading">
              <h2>{STATUS_META[status].label}</h2>
              <span className={`count-pill ${STATUS_META[status].tone}`}>{items.length}</span>
            </div>
            <div className="progress-list">
              {items.map((item) => (
                <ProgressCard item={item} key={item.title} />
              ))}
            </div>
          </section>
        ))}
      </section>
    </main>
  );
}

// 展示单个步骤的状态、更新时间与完成证据。
function ProgressCard({ item }) {
  const meta = STATUS_META[item.status] || STATUS_META.todo;
  return (
    <article className={`progress-card ${meta.tone}`}>
      <div className="card-topline">
        <span>{meta.label}</span>
        <time dateTime={item.updatedAt}>{item.updatedAt}</time>
      </div>
      <h3>{item.title}</h3>
      <p>{item.summary}</p>
      <div className="evidence-list" aria-label={`${item.title} 证据`}>
        {item.evidence.map((evidence) => (
          <span key={evidence}>{evidence}</span>
        ))}
      </div>
    </article>
  );
}

// 将项目进展页挂载到独立入口节点。
createRoot(document.getElementById("progress-root")).render(
  <React.StrictMode>
    <ProgressPage />
  </React.StrictMode>,
);
