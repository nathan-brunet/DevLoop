<?php
// DevLoop-owned capability fixture. It never reads a target project or .env.
declare(strict_types=1);

$path = sys_get_temp_dir() . '/devloop-sqlite-capability.sqlite';
@unlink($path);
$checks = ['sqlite:available'];
function expectConstraint(callable $operation, string $fragment): void {
    try { $operation(); }
    catch (PDOException $exception) {
        if (str_contains(strtoupper($exception->getMessage()), strtoupper($fragment))) { return; }
        throw new RuntimeException('unexpected constraint error: ' . $exception->getMessage());
    }
    throw new RuntimeException('expected constraint was not enforced: ' . $fragment);
}
try {
    $pdo = new PDO('sqlite:' . $path, null, null, [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
    $pdo->exec('PRAGMA foreign_keys = ON');
    if ((int) $pdo->query('PRAGMA foreign_keys')->fetchColumn() !== 1) { throw new RuntimeException('foreign keys disabled'); }
    $checks[] = 'sqlite:foreign-keys';
    $pdo->exec('CREATE TABLE parents (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE)');
    $pdo->exec('CREATE TABLE children (id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL, label TEXT NOT NULL, FOREIGN KEY(parent_id) REFERENCES parents(id))');
    $checks[] = 'sql:create-tables';
    $pdo->exec("INSERT INTO parents(email) VALUES ('fixture@example.test')");
    $pdo->exec("INSERT INTO children(parent_id,label) VALUES (1,'initial')");
    if ($pdo->query('SELECT label FROM children WHERE parent_id = 1')->fetchColumn() !== 'initial') { throw new RuntimeException('insert/read failed'); }
    $pdo->exec("UPDATE children SET label = 'updated' WHERE parent_id = 1");
    if ($pdo->query('SELECT label FROM children WHERE parent_id = 1')->fetchColumn() !== 'updated') { throw new RuntimeException('update failed'); }
    $checks[] = 'sql:insert-read-update';
    expectConstraint(fn() => $pdo->exec("INSERT INTO parents(email) VALUES ('fixture@example.test')"), 'UNIQUE');
    $checks[] = 'sql:unique';
    expectConstraint(fn() => $pdo->exec('INSERT INTO children(parent_id,label) VALUES (1,NULL)'), 'NOT NULL');
    $checks[] = 'sql:not-null';
    expectConstraint(fn() => $pdo->exec("INSERT INTO children(parent_id,label) VALUES (99,'orphan')"), 'FOREIGN KEY');
    $checks[] = 'sql:foreign-key';
    $pdo->beginTransaction();
    $pdo->exec("INSERT INTO children(parent_id,label) VALUES (1,'rollback')");
    $pdo->rollBack();
    if ((int) $pdo->query("SELECT COUNT(*) FROM children WHERE label = 'rollback'")->fetchColumn() !== 0) { throw new RuntimeException('rollback failed'); }
    $checks[] = 'sql:transaction-rollback';
    $pdo->exec('DELETE FROM children WHERE parent_id = 1');
    $pdo->exec('DELETE FROM parents WHERE id = 1');
    if ((int) $pdo->query('SELECT COUNT(*) FROM parents WHERE id = 1')->fetchColumn() !== 0) { throw new RuntimeException('delete failed'); }
    $checks[] = 'sql:delete';
    $pdo->exec("INSERT INTO parents(email) VALUES ('persisted@example.test')");
    if ($pdo->query('PRAGMA integrity_check')->fetchColumn() !== 'ok') { throw new RuntimeException('integrity check failed'); }
    $checks[] = 'sqlite:integrity-check';
    $pdo = null;
    $reopened = new PDO('sqlite:' . $path);
    if ($reopened->query('SELECT email FROM parents')->fetchColumn() !== 'persisted@example.test') { throw new RuntimeException('persistence failed'); }
    $checks[] = 'sqlite:file-persistence';
    echo json_encode(['format' => 'devloop-sqlite-controls-v1', 'engine' => 'sqlite', 'mode' => 'file',
        'controls_executed' => count($checks), 'controls_passed' => $checks, 'controls_failed' => [],
        'integrity_check' => 'ok'], JSON_THROW_ON_ERROR), PHP_EOL;
} finally {
    @unlink($path);
}
