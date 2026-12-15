<?php
// DevLoop-owned capability fixture. It never reads a project, .env or SQL file.
declare(strict_types=1);

$required = ['DB_HOST', 'DB_PORT', 'DB_DATABASE', 'DB_USERNAME', 'DB_PASSWORD'];
foreach ($required as $key) { if (getenv($key) === false || getenv($key) === '') { throw new RuntimeException('missing controlled database setting'); } }
$checks = [];
function expectConstraint(callable $operation, int $driverCode, string $sqlState): void {
    try { $operation(); }
    catch (PDOException $exception) {
        $info = $exception->errorInfo;
        if ($exception->getCode() === $sqlState && is_array($info) && ($info[1] ?? null) === $driverCode) { return; }
        throw new RuntimeException('unexpected constraint error');
    }
    throw new RuntimeException('expected constraint was not enforced: ' . $driverCode);
}
try {
    $dsn = 'mysql:host=' . getenv('DB_HOST') . ';port=' . getenv('DB_PORT') . ';dbname=' . getenv('DB_DATABASE') . ';charset=utf8mb4';
    $pdo = new PDO($dsn, (string)getenv('DB_USERNAME'), (string)getenv('DB_PASSWORD'), [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
    if (!str_starts_with((string)$pdo->query('SELECT VERSION()')->fetchColumn(), '8.4.')) { throw new RuntimeException('unexpected MySQL version'); }
    if ((string)$pdo->query('SELECT 1')->fetchColumn() !== '1') { throw new RuntimeException('connection probe failed'); }
    $checks[] = 'mysql:available';
    $pdo->exec('CREATE TABLE parents (id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, email VARCHAR(255) NOT NULL UNIQUE) ENGINE=InnoDB');
    $pdo->exec('CREATE TABLE children (id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, parent_id BIGINT UNSIGNED NOT NULL, label VARCHAR(255) NOT NULL, CONSTRAINT children_parent_fk FOREIGN KEY(parent_id) REFERENCES parents(id)) ENGINE=InnoDB');
    $checks[] = 'sql:create-tables';
    $pdo->exec("INSERT INTO parents(email) VALUES ('fixture@example.test')");
    $pdo->exec("INSERT INTO children(parent_id,label) VALUES (1,'initial')");
    if ($pdo->query('SELECT label FROM children WHERE parent_id = 1')->fetchColumn() !== 'initial') { throw new RuntimeException('insert/read failed'); }
    $pdo->exec("UPDATE children SET label = 'updated' WHERE parent_id = 1");
    if ($pdo->query('SELECT label FROM children WHERE parent_id = 1')->fetchColumn() !== 'updated') { throw new RuntimeException('update failed'); }
    $checks[] = 'sql:insert-read-update';
    expectConstraint(fn() => $pdo->exec("INSERT INTO parents(email) VALUES ('fixture@example.test')"), 1062, '23000'); $checks[] = 'sql:unique';
    expectConstraint(fn() => $pdo->exec('INSERT INTO children(parent_id,label) VALUES (1,NULL)'), 1048, '23000'); $checks[] = 'sql:not-null';
    expectConstraint(fn() => $pdo->exec("INSERT INTO children(parent_id,label) VALUES (99,'orphan')"), 1452, '23000'); $checks[] = 'sql:foreign-key';
    $pdo->beginTransaction(); $pdo->exec("INSERT INTO children(parent_id,label) VALUES (1,'rollback')"); $pdo->rollBack();
    if ((int)$pdo->query("SELECT COUNT(*) FROM children WHERE label = 'rollback'")->fetchColumn() !== 0) { throw new RuntimeException('rollback failed'); }
    $checks[] = 'sql:transaction-rollback';
    $pdo->exec('DELETE FROM children WHERE parent_id = 1'); $pdo->exec('DELETE FROM parents WHERE id = 1');
    if ((int)$pdo->query('SELECT COUNT(*) FROM parents')->fetchColumn() !== 0 ||
        (int)$pdo->query('SELECT COUNT(*) FROM children')->fetchColumn() !== 0) { throw new RuntimeException('delete failed'); }
    $checks[] = 'sql:delete';
    $pdo->exec("INSERT INTO parents(email) VALUES ('persisted@example.test')"); $pdo = null;
    $reopened = new PDO($dsn, (string)getenv('DB_USERNAME'), (string)getenv('DB_PASSWORD'));
    if ($reopened->query('SELECT email FROM parents')->fetchColumn() !== 'persisted@example.test') { throw new RuntimeException('reconnect persistence failed'); }
    $checks[] = 'mysql:reconnect-persistence';
    if ((int)$reopened->query('SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()')->fetchColumn() !== 2) { throw new RuntimeException('validation database isolation failed'); }
    $checks[] = 'mysql:validation-isolation';
    echo json_encode(['format' => 'devloop-mysql-controls-v1', 'engine' => 'mysql', 'controls_executed' => count($checks),
        'controls_passed' => $checks, 'controls_failed' => [], 'integrity_check' => 'ok'], JSON_THROW_ON_ERROR), PHP_EOL;
} catch (Throwable $exception) {
    echo json_encode(['format' => 'devloop-mysql-controls-v1', 'engine' => 'mysql', 'controls_executed' => count($checks) + 1,
        'controls_passed' => $checks, 'controls_failed' => [['control' => 'mysql:execution', 'message' => 'trusted fixture failed']], 'integrity_check' => null], JSON_THROW_ON_ERROR), PHP_EOL;
    exit(1);
}
