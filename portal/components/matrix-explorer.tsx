"use client";

import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import styles from "./matrix-explorer.module.css";

export type Question = {
  id: string;
  topic: number;
  setter: number;
  difficulty: number;
  text: string;
  options: string[];
};

type Paper = {
  centre: number;
  round: number;
  variant: number;
  questions: string[];
  option_order: number[][];
};

export type Batch = {
  bank_sha256: string;
  round: number;
  matrix: string[][];
  papers: Paper[];
  certificate: {
    valid: boolean;
    errors: string[];
    papers: number;
    score_spread: number[];
    max_per_setter: number;
    max_shared_by_2: number;
    max_papers_sharing_two_questions: number;
  };
};

type View = "bank" | "matrix" | "data";

const TOPICS = [
  "Physics · Mechanics",
  "Physics · Thermodynamics and waves",
  "Physics · Electricity and magnetism",
  "Physics · Optics and modern physics",
  "Chemistry · Physical",
  "Chemistry · Organic",
  "Chemistry · Inorganic",
  "Biology · Cell biology and genetics",
  "Biology · Human physiology",
  "Biology · Plants and ecology",
];
const ROWS_PER_TOPIC = 9;
const PAGE_SIZE = 12;
const SETTER_CAP = 6;
const OVERLAP_CAP = 3;

function topicName(topic: number) {
  return TOPICS[topic] ?? `Topic ${topic + 1}`;
}

function difficultyBand(value: number) {
  if (value < -0.75) return "Easy";
  if (value > 0.75) return "Hard";
  return "Medium";
}

function QuestionDetail({ question, order, position }: { question?: Question; order?: number[]; position?: number }) {
  if (!question) {
    return (
      <aside className={styles.inspector}>
        <h3>Question details</h3>
        <p className={styles.muted}>Select a question to see its text and choices.</p>
      </aside>
    );
  }

  const options = order ? order.map((index) => question.options[index]) : question.options;
  return (
    <aside className={styles.inspector} aria-label="Question details">
      <span className={styles.questionId}>{question.id}{position && ` · Paper question ${position}`}</span>
      <h3>{question.text}</h3>
      <dl className={styles.questionMeta}>
        <div><dt>Topic</dt><dd>{topicName(question.topic)}</dd></div>
        <div><dt>Difficulty</dt><dd>{difficultyBand(question.difficulty)} ({question.difficulty.toFixed(2)})</dd></div>
        <div><dt>Setter</dt><dd>{question.setter}</dd></div>
      </dl>
      <ol className={styles.options} type="A">
        {options.map((option, index) => <li key={index}>{option}</li>)}
      </ol>
    </aside>
  );
}

function BankView({ bank }: { bank: Question[] }) {
  const [query, setQuery] = useState("");
  const [topic, setTopic] = useState("");
  const [difficulty, setDifficulty] = useState("");
  const [setter, setSetter] = useState("");
  const [page, setPage] = useState(0);
  const [selectedId, setSelectedId] = useState<string>();
  const setters = useMemo(() => Array.from(new Set(bank.map((question) => question.setter))).sort((a, b) => a - b), [bank]);
  const matches = useMemo(() => {
    const term = query.trim().toLowerCase();
    return bank.filter((question) => (
      (!term || question.id.toLowerCase().includes(term) || question.text.toLowerCase().includes(term)) &&
      (!topic || question.topic === Number(topic)) &&
      (!difficulty || difficultyBand(question.difficulty) === difficulty) &&
      (!setter || question.setter === Number(setter))
    ));
  }, [bank, query, topic, difficulty, setter]);
  const pageCount = Math.max(1, Math.ceil(matches.length / PAGE_SIZE));
  const currentPage = Math.min(page, pageCount - 1);
  const resultPage = matches.slice(currentPage * PAGE_SIZE, (currentPage + 1) * PAGE_SIZE);
  const selected = resultPage.find((question) => question.id === selectedId) ?? resultPage[0];

  function filter(setValue: (value: string) => void, value: string) {
    setValue(value);
    setPage(0);
    setSelectedId(undefined);
  }

  return (
    <div className={styles.workspace}>
      <aside className={styles.controls} aria-label="Question bank filters">
        <h3>Filter questions</h3>
        <label>Search <input type="search" value={query} placeholder="Question text or ID" onChange={(event) => filter(setQuery, event.target.value)} /></label>
        <label>Topic <select value={topic} onChange={(event) => filter(setTopic, event.target.value)}>
          <option value="">All topics</option>
          {TOPICS.map((name, index) => <option value={index} key={name}>{name}</option>)}
        </select></label>
        <label>Difficulty <select value={difficulty} onChange={(event) => filter(setDifficulty, event.target.value)}>
          <option value="">All difficulties</option>
          <option>Easy</option><option>Medium</option><option>Hard</option>
        </select></label>
        <label>Setter <select value={setter} onChange={(event) => filter(setSetter, event.target.value)}>
          <option value="">All setters</option>
          {setters.map((number) => <option value={number} key={number}>Setter {number}</option>)}
        </select></label>
        <p className={styles.muted}>Synthetic bank. Answers are unverified.</p>
      </aside>
      <section className={styles.mainPanel} aria-label="Question results">
        <div className={styles.panelHeader}>
          <h3>Questions</h3>
          <span className={styles.muted} role="status">{matches.length.toLocaleString("en-IN")} of {bank.length.toLocaleString("en-IN")}</span>
        </div>
        <div className={styles.resultList}>
          {resultPage.map((question) => (
            <button type="button" key={question.id} aria-pressed={selected?.id === question.id} onClick={() => setSelectedId(question.id)}>
              <span className={styles.questionId}>{question.id}</span>
              <span>{question.text}</span>
            </button>
          ))}
          {resultPage.length === 0 && <p className={styles.empty}>No questions match these filters.</p>}
        </div>
        {pageCount > 1 && <div className={styles.pagination}>
          <button type="button" disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}>Previous</button>
          <span>Page {currentPage + 1} of {pageCount}</span>
          <button type="button" disabled={currentPage === pageCount - 1} onClick={() => setPage(currentPage + 1)}>Next</button>
        </div>}
      </section>
      <QuestionDetail question={selected} />
    </div>
  );
}

function CentreSelect({ papers, centre, onSelect, exclude, compare = false }: {
  papers: Paper[];
  centre: number | null;
  onSelect: (centre: number | null) => void;
  exclude?: number;
  compare?: boolean;
}) {
  return (
    <label>{compare ? "Compare with" : "Centre"}
      <select value={centre ?? ""} onChange={(event) => onSelect(event.target.value === "" ? null : Number(event.target.value))}>
        {compare && <option value="">None</option>}
        {papers.filter((paper) => paper.centre !== exclude).map((paper) => (
          <option key={paper.centre} value={paper.centre}>Centre {paper.centre}</option>
        ))}
      </select>
    </label>
  );
}

function Certificate({ batch, topicCounts }: { batch: Batch; topicCounts: number[] }) {
  const { certificate } = batch;
  return (
    <section className={styles.certificate} aria-label="Frozen batch validator results">
      <div className={styles.panelHeader}>
        <h3>Batch validation</h3>
        <span className={certificate.valid ? styles.passed : styles.failed}>
          {certificate.valid ? "Passed" : "Failed"} · {certificate.papers} {certificate.papers === 1 ? "paper" : "papers"}
        </span>
      </div>
      <dl>
        <div>
          <dt>Topic balance</dt>
          <dd>{topicCounts.filter((count) => count === ROWS_PER_TOPIC).length}/{TOPICS.length} topics at {ROWS_PER_TOPIC}</dd>
        </div>
        <div><dt>Most from one setter</dt><dd>{certificate.max_per_setter} of {SETTER_CAP} allowed</dd></div>
        <div><dt>Maximum overlap</dt><dd>{certificate.max_shared_by_2} of {OVERLAP_CAP} allowed</dd></div>
        <div><dt>Largest score spread</dt><dd>{Math.max(...certificate.score_spread).toFixed(3)} of 0.500 allowed</dd></div>
      </dl>
      {certificate.errors.length > 0 && <ul>{certificate.errors.map((error, index) => <li key={index}>{error}</li>)}</ul>}
    </section>
  );
}

function AssignmentList({ paper, questions }: { paper: Paper; questions: Map<string, Question> }) {
  const [position, setPosition] = useState(0);
  return (
    <>
      <section className={styles.mainPanel} aria-label={`Centre ${paper.centre} paper order`}>
        <div className={styles.panelHeader}>
          <h3>Centre {paper.centre} paper order</h3>
          <span className={styles.muted}>{paper.questions.length} questions</span>
        </div>
        <div className={`${styles.resultList} ${styles.assignmentList}`}>
          {paper.questions.map((id, index) => (
            <button key={id} type="button" aria-pressed={index === position} onClick={() => setPosition(index)}>
              <span className={styles.questionId}>{index + 1} · {id}</span>
              <span>{questions.get(id)?.text ?? id}</span>
            </button>
          ))}
        </div>
      </section>
      <QuestionDetail question={questions.get(paper.questions[position])} order={paper.option_order[position]} position={position + 1} />
    </>
  );
}

type GridProps = {
  rows: string[][];
  firstRow: number;
  primary: Set<string>;
  secondary: Set<string>;
  revealed: number;
  selectedId?: string;
  onSelect: (id: string) => void;
};

function MatrixGrid({ rows, firstRow, primary, secondary, revealed, selectedId, onSelect }: GridProps) {
  const [cursor, setCursor] = useState(0);
  const table = useRef<HTMLTableElement>(null);
  const columns = rows[0]?.length ?? 0;

  function move(event: KeyboardEvent<HTMLButtonElement>, row: number, column: number) {
    switch (event.key) {
      case "ArrowUp": row -= 1; break;
      case "ArrowDown": row += 1; break;
      case "ArrowLeft": column -= 1; break;
      case "ArrowRight": column += 1; break;
      case "Home": column = 0; break;
      case "End": column = columns - 1; break;
      default: return;
    }

    event.preventDefault();
    const next = Math.max(0, Math.min(row, rows.length - 1)) * columns + Math.max(0, Math.min(column, columns - 1));
    table.current?.querySelector<HTMLButtonElement>(`[data-cell="${next}"]`)?.focus();
  }

  return (
    <div className={styles.gridScroll}>
      <table className={styles.grid} aria-label="Question matrix. Use arrow keys to move between cells." ref={table}>
        <thead><tr><th scope="col">Row</th>{Array.from({ length: columns }, (_, column) => <th scope="col" key={column}>{column + 1}</th>)}</tr></thead>
        <tbody>
          {rows.map((row, rowIndex) => (
            <tr key={firstRow + rowIndex} className={(firstRow + rowIndex) % ROWS_PER_TOPIC === 0 ? styles.topicStart : undefined}>
              <th scope="row">{firstRow + rowIndex + 1}</th>
              {row.map((id, column) => {
                const index = rowIndex * columns + column;
                const isPrimary = rowIndex < revealed && primary.has(id);
                const isSecondary = rowIndex < revealed && secondary.has(id);
                const shared = isPrimary && isSecondary;
                const mark = shared ? "shared" : isPrimary ? "primary" : isSecondary ? "secondary" : undefined;
                const symbol = shared ? "◆" : isPrimary ? "●" : isSecondary ? "○" : "";
                const annotation = shared ? ", both centres" : isPrimary ? ", selected centre" : isSecondary ? ", comparison centre" : "";
                return (
                  <td key={id}>
                    <button type="button" data-cell={index} data-mark={mark} tabIndex={cursor === index ? 0 : -1}
                      aria-label={`${id}, row ${firstRow + rowIndex + 1}, column ${column + 1}${annotation}`}
                      title={`${id}${annotation}`} aria-pressed={id === selectedId}
                      onFocus={() => setCursor(index)} onKeyDown={(event) => move(event, rowIndex, column)} onClick={() => onSelect(id)}>
                      {symbol}
                    </button>
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function FrozenBatch({ bank, batch, view }: { bank: Question[]; batch: Batch; view: "matrix" | "data" }) {
  const [centre, setCentre] = useState(batch.papers[0].centre);
  const [comparison, setComparison] = useState<number | null>(null);
  const [scope, setScope] = useState("0");
  const [revealed, setRevealed] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [selectedId, setSelectedId] = useState<string>();

  const questions = useMemo(() => new Map(bank.map((question) => [question.id, question])), [bank]);
  const paper = batch.papers.find((candidate) => candidate.centre === centre) ?? batch.papers[0];
  const comparisonPaper = batch.papers.find((candidate) => candidate.centre === comparison);
  const primary = useMemo(() => new Set(paper.questions), [paper]);
  const secondary = useMemo(() => new Set(comparisonPaper?.questions), [comparisonPaper]);
  const shared = paper.questions.filter((id) => secondary.has(id)).length;
  const topicCounts = Array.from({ length: TOPICS.length }, () => 0);
  for (const id of paper.questions) {
    const topic = questions.get(id)?.topic;
    if (topic !== undefined) topicCounts[topic] += 1;
  }
  const firstRow = scope === "all" ? 0 : Number(scope) * ROWS_PER_TOPIC;
  const rows = useMemo(() => scope === "all" ? batch.matrix : batch.matrix.slice(firstRow, firstRow + ROWS_PER_TOPIC),
    [batch.matrix, firstRow, scope]);
  const isPlaying = view === "matrix" && playing && revealed < rows.length;
  const activeId = selectedId ?? rows[revealed - 1]?.find((id) => primary.has(id));

  useEffect(() => {
    if (!isPlaying) return;
    const timer = window.setTimeout(() => setRevealed(revealed + 1), 360);
    return () => window.clearTimeout(timer);
  }, [isPlaying, revealed]);

  function reset() {
    setRevealed(0);
    setPlaying(false);
    setSelectedId(undefined);
  }

  function pickCentre(value: number | null) {
    if (value === null) return;
    if (value === comparison) setComparison(null);
    setCentre(value);
    reset();
  }

  function changeScope(value: string) {
    setScope(value);
    setPlaying(false);
    setSelectedId(undefined);
    setRevealed(value === "all" ? batch.matrix.length : 0);
  }

  function togglePlayback() {
    if (isPlaying) {
      setPlaying(false);
      return;
    }
    if (revealed >= rows.length) setRevealed(0);
    setSelectedId(undefined);
    setPlaying(true);
  }

  return (
    <>
      <div className={styles.workspace}>
        <aside className={styles.controls} aria-label="Frozen batch controls">
          <h3>{view === "matrix" ? "Matrix view" : "Paper view"}</h3>
          {view === "matrix" && <label>Rows <select value={scope} onChange={(event) => changeScope(event.target.value)}>
            <option value="all">All {batch.matrix.length} rows</option>
            {TOPICS.map((name, index) => <option key={name} value={index}>{name}</option>)}
          </select></label>}
          <CentreSelect papers={batch.papers} centre={centre} onSelect={pickCentre} />
          {view === "matrix" && <>
            <CentreSelect papers={batch.papers} centre={comparison} onSelect={setComparison} exclude={centre} compare />
            <ul className={styles.legend}>
              <li><span data-mark="primary">●</span> Centre {centre}</li>
              {comparison !== null && <>
                <li><span data-mark="secondary">○</span> Centre {comparison}</li>
                <li><span data-mark="shared">◆</span> Shared by both ({shared} in paper)</li>
              </>}
            </ul>
          </>}
        </aside>
        {view === "data" ? <AssignmentList key={paper.centre} paper={paper} questions={questions} /> : <>
          <section className={styles.mainPanel} aria-label="Frozen question matrix">
            <div className={styles.panelHeader}>
              <h3>{scope === "all" ? "All topics" : topicName(Number(scope))}</h3>
              <span className={styles.muted}>{rows.length} × {rows[0]?.length ?? 0}</span>
            </div>
            <div className={styles.playback}>
              <button type="button" className={styles.play} onClick={togglePlayback}>{isPlaying ? "Pause" : revealed >= rows.length ? "Replay" : "Play"}</button>
              <button type="button" disabled={revealed >= rows.length} onClick={() => { setPlaying(false); setSelectedId(undefined); setRevealed(revealed + 1); }}>Step</button>
              <button type="button" disabled={revealed === rows.length} onClick={() => { setRevealed(rows.length); setPlaying(false); }}>Show all picks</button>
              <span className={styles.muted}>{revealed} of {rows.length} rows revealed</span>
            </div>
            <MatrixGrid key={scope} rows={rows} firstRow={firstRow} primary={primary} secondary={secondary}
              revealed={revealed} selectedId={activeId} onSelect={(id) => { setPlaying(false); setSelectedId(id); }} />
          </section>
          <QuestionDetail question={activeId ? questions.get(activeId) : undefined} />
        </>}
      </div>
      <Certificate batch={batch} topicCounts={topicCounts} />
    </>
  );
}

export default function MatrixExplorer({ bank, batch, view }: { bank: Question[]; batch: Batch | null; view: View }) {
  const ready = batch !== null && batch.papers.length > 0;

  return (
    <section className={styles.explorer} aria-label="Batch inspection">
      {view === "bank" ? <BankView bank={bank} /> : ready ? <FrozenBatch key={`${batch.bank_sha256}-${view}`} bank={bank} batch={batch} view={view} /> : (
        <p className={styles.empty}>Generate a certified batch to inspect the matrix and paper assignments.</p>
      )}
    </section>
  );
}
