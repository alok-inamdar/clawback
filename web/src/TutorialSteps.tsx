export function BillArt({ className = "bill-art" }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 64 80" aria-hidden="true" focusable="false">
      <path d="M9 4h31l15 15v57H9z" className="bill-art-paper" />
      <path d="M40 4v15h15" className="bill-art-fold" fill="none" strokeWidth="2" />
      <rect x="17" y="24" width="21" height="4.5" rx="2.2" className="bill-art-ink" />
      <rect x="17" y="35" width="29" height="3" rx="1.5" className="bill-art-soft" />
      <rect x="17" y="43" width="29" height="3" rx="1.5" className="bill-art-soft" />
      <rect x="17" y="51" width="18" height="3" rx="1.5" className="bill-art-soft" />
      <rect x="17" y="63" width="16" height="5" rx="2.5" className="bill-art-ink" />
    </svg>
  );
}

function DownloadIcon({ className = "button-icon" }: { className?: string } = {}) {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" className={className}>
      <path
        d="M12 3v12m0 0 4-4m-4 4-4-4M5 20h14"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function SearchIcon({ className = "how-svg" }: { className?: string }) {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" className={className}>
      <circle cx="11" cy="11" r="6.5" fill="none" stroke="currentColor" strokeWidth="1.8" />
      <path
        d="m16 16 4.5 4.5"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
      />
    </svg>
  );
}

const HOW_IT_WORKS = [
  {
    num: 1,
    title: "Check",
    copy: "ClawBack opens the newest saved copy and tests every invoice inside it.",
    icon: "check",
  },
  {
    num: 2,
    title: "Search",
    copy: "If an invoice is broken, OpenClaw decides which older copies to look in.",
    icon: "search",
  },
  {
    num: 3,
    title: "Prove",
    copy: "ClawBack builds a fixed copy, checks it again, and gives you the invoice to download.",
    icon: "prove",
  },
] as const;

export function HowItWorksSteps() {
  return (
    <ol className="how-steps" role="list">
      {HOW_IT_WORKS.map((step) => (
        <li key={step.title} className="how-step">
          <span className={`how-icon${step.icon === "search" ? " how-icon-agent" : ""}`} aria-hidden="true">
            {step.icon === "check" ? (
              <BillArt className="how-art" />
            ) : step.icon === "search" ? (
              <SearchIcon />
            ) : (
              <DownloadIcon className="how-svg" />
            )}
          </span>
          <h3 className="how-title">
            {step.num} · {step.title}
          </h3>
          <p className="how-copy">{step.copy}</p>
        </li>
      ))}
    </ol>
  );
}

export function HowClawBackWorks() {
  return (
    <details className="disclosure card dev-master how-works">
      <summary>
        <span className="summary-label">How ClawBack works</span>
        <span className="summary-count">How it works &amp; run your own check</span>
      </summary>
      <div className="disclosure-body">
        <section className="how-works-section" aria-labelledby="how-works-steps-title">
          <h2 id="how-works-steps-title" className="subsection-title">
            How it works
          </h2>
          <HowItWorksSteps />
        </section>
        <section className="how-works-section" aria-labelledby="how-works-operator-title">
          <h2 id="how-works-operator-title" className="subsection-title">
            Run your own check
          </h2>
          <ol className="operator-steps" role="list">
            <li className="operator-step">
              <h3 className="scene-subtitle">1. Make a sealed check in a local terminal</h3>
              <p className="scene-text">
                With the local controller and practice files running from the project root, run:
              </p>
              <figure className="code-figure">
                <figcaption id="demo-db-command-caption" className="code-caption">
                  This damages only the newest copy’s database file
                </figcaption>
                <pre
                  role="region"
                  aria-labelledby="demo-db-command-caption"
                  tabIndex={0}
                  className="code-block"
                >
                  <code>.venv/bin/python -m clawback.cli challenge create --fault 0:database:damaged_dump</code>
                </pre>
              </figure>
              <p className="scene-note">
                The command prints a public check number. Its hidden plan stays sealed until the check ends. The browser
                cannot run this command.
              </p>
            </li>
            <li className="operator-step">
              <h3 className="scene-subtitle">2. Ask OpenClaw to join and look for an older working copy</h3>
              <blockquote className="prompt-box prompt-quote">
                “Use the ClawBack skill to start challenge &lt;CHALLENGE_ID&gt; with a 24-hour recovery target. The
                newest backup’s database dump is damaged. Search for an older valid base and tell me whether customers
                can download their invoices.”
              </blockquote>
              <p className="scene-note">
                Share only the public check number. Do not tell OpenClaw which older copy works. Never share agent
                tokens or other secrets.
              </p>
            </li>
            <li className="operator-step">
              <h3 className="scene-subtitle">3. Come back and open the saved check</h3>
              <p className="scene-text">
                When the check finishes, reload Past checks or reopen this page. If a matching saved check exists, “A
                damaged newest copy” opens it. Otherwise open it from Past checks.
              </p>
            </li>
          </ol>
        </section>
      </div>
    </details>
  );
}
