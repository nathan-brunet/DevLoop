<?php
// Fixed DevLoop launcher: no project command, Composer config or PHPUnit XML.
declare(strict_types=1);
const FORMAT = 'laravel-api-phpunit-v1';
const TOOLCHAIN = 'devloop-laravel-api-toolchain-v1';
$workspace = '/workspace'; $application = '/tmp/devloop-laravel-app'; $reports = '/tmp/devloop-laravel-report';
$controls = ['preflight:laravel-api'];
$databaseEngine = 'unknown'; $databaseVerified = false;
const MAX_JUNIT_BYTES = 4000000;
const MAX_OUTPUT_BYTES = 4096;
const REDACTION_OVERLAP_BYTES = 1024;
$knownSecrets = [];
function removeTree(string $path): void {
    if (!is_dir($path)) return;
    $items = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($path, FilesystemIterator::SKIP_DOTS), RecursiveIteratorIterator::CHILD_FIRST);
    foreach ($items as $item) { $item->isDir() ? rmdir($item->getPathname()) : unlink($item->getPathname()); }
    rmdir($path);
}
function copyTree(string $source, string $destination): void {
    mkdir($destination, 0700, true);
    $items = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($source, FilesystemIterator::SKIP_DOTS), RecursiveIteratorIterator::SELF_FIRST);
    foreach ($items as $item) {
        $relative = str_replace('\\', '/', substr($item->getPathname(), strlen($source) + 1));
        if (preg_match('#^(?:vendor|node_modules|storage/logs|bootstrap/cache|\.env(?:\.|$)|.*\.(?:sqlite|sqlite3|db))#', $relative)) continue;
        $target = $destination . '/' . $relative;
        if ($item->isDir()) { if (!is_dir($target)) mkdir($target, 0700, true); }
        elseif ($item->isFile() && !is_link($item->getPathname())) { copy($item->getPathname(), $target); }
        else throw new RuntimeException('unsafe snapshot item');
    }
}
function safeExcerpt(string $value): string {
    global $knownSecrets;
    foreach ($knownSecrets as $secret) if (is_string($secret) && $secret !== '') $value = str_replace($secret, '[redacted]', $value);
    $value = preg_replace('/(?i)(password|pwd|db_password|app_key)\s*(=|:)?\s*[^\s\'\"]+/', '$1=[redacted]', $value) ?? '';
    $value = preg_replace('/[^\P{C}\n\r\t]/u', '', $value) ?? '';
    return substr($value, 0, MAX_OUTPUT_BYTES);
}
function emitProof(int $exit, array $controls, array $failed, array $counts, string $stdout, string $stderr,
                   string $category = 'unknown', string $engine = 'unknown', bool $databaseVerified = false,
                   ?string $junit = null): void {
    $proof = ['format'=>FORMAT,'toolchain_contract'=>TOOLCHAIN,'phpunit_exit_code'=>$exit,
      'controls_executed'=>count($controls)+count($failed),'controls_passed'=>$controls,'controls_failed'=>$failed,
      'tests'=>$counts['tests'],'failures'=>$counts['failures'],'errors'=>$counts['errors'],
      'skipped'=>$counts['skipped'],'incomplete'=>$counts['incomplete'],
      'diagnostic_category'=>$category,'database_engine'=>$engine,'database_connection_verified'=>$databaseVerified,
      'phpunit_stdout_excerpt'=>safeExcerpt($stdout),'phpunit_stderr_excerpt'=>safeExcerpt($stderr)];
    if ($junit !== null && is_file($junit)) { $proof['junit_report_bytes'] = filesize($junit); $proof['junit_report_sha256'] = hash_file('sha256', $junit); }
    echo json_encode($proof, JSON_UNESCAPED_UNICODE|JSON_UNESCAPED_SLASHES|JSON_INVALID_UTF8_SUBSTITUTE), PHP_EOL;
}
try {
    if (getenv('DEVLOOP_LARAVEL_API_CONTRACT') !== TOOLCHAIN) throw new RuntimeException('toolchain contract mismatch');
    removeTree($application); mkdir($reports,0700,true); copyTree($workspace,$application);
    foreach (['storage/framework/cache','storage/framework/sessions','storage/framework/views','bootstrap/cache'] as $dir) if (!is_dir($application.'/'.$dir)) mkdir($application.'/'.$dir,0700,true);
    mkdir($application.'/vendor',0700,true);
    file_put_contents($application.'/vendor/autoload.php', "<?php require '/opt/devloop-laravel-toolchain/vendor/autoload.php'; spl_autoload_register(function(\$class){\$map=['App\\\\'=>'app/','Tests\\\\'=>'tests/','Database\\\\Factories\\\\'=>'database/factories/','Database\\\\Seeders\\\\'=>'database/seeders/'];foreach(\$map as \$prefix=>\$directory){if(str_starts_with(\$class,\$prefix)){\$path=__DIR__.'/../'.\$directory.str_replace('\\\\','/',substr(\$class,strlen(\$prefix))).'.php';if(is_file(\$path))require \$path;}}});");
    $controls[]='workspace:prepared'; $junit=$reports.'/junit.xml';
    $environment=['APP_ENV'=>'testing','APP_DEBUG'=>'false','APP_KEY'=>'base64:'.base64_encode(random_bytes(32)),
      'CACHE_STORE'=>'array','SESSION_DRIVER'=>'array','QUEUE_CONNECTION'=>'sync','MAIL_MAILER'=>'array',
      'DB_CONNECTION'=>getenv('DB_CONNECTION')?:'sqlite','DB_DATABASE'=>getenv('DB_DATABASE')?:'','DB_FOREIGN_KEYS'=>'true',
      'DB_HOST'=>getenv('DB_HOST')?:'','DB_PORT'=>getenv('DB_PORT')?:'','DB_USERNAME'=>getenv('DB_USERNAME')?:'','DB_PASSWORD'=>getenv('DB_PASSWORD')?:'',
      'DB_URL'=>'','DATABASE_URL'=>'','APP_CONFIG_CACHE'=>'/tmp/devloop-config.php','APP_EVENTS_CACHE'=>'/tmp/devloop-events.php',
      'APP_PACKAGES_CACHE'=>'/tmp/devloop-packages.php','APP_ROUTES_CACHE'=>'/tmp/devloop-routes.php','APP_SERVICES_CACHE'=>'/tmp/devloop-services.php',
      'PATH'=>'/opt/devloop-laravel-toolchain/vendor/bin:/usr/local/bin:/usr/bin:/bin'];
    $knownSecrets=[$environment['APP_KEY'],$environment['DB_PASSWORD']];
    $databaseEngine=$environment['DB_CONNECTION'];
    if ($databaseEngine === 'sqlite') {
        $environment['DB_DATABASE']='/tmp/devloop-laravel.sqlite'; @unlink($environment['DB_DATABASE']);
        $pdo=new PDO('sqlite:'.$environment['DB_DATABASE'],null,null,[PDO::ATTR_ERRMODE=>PDO::ERRMODE_EXCEPTION]);
        $pdo->exec('PRAGMA foreign_keys = ON');
        if ((int)$pdo->query('PRAGMA foreign_keys')->fetchColumn() !== 1 || !is_file($environment['DB_DATABASE'])) throw new RuntimeException('SQLite connection or foreign key setup failed');
    } elseif ($databaseEngine === 'mysql') {
        foreach (['DB_HOST','DB_DATABASE','DB_USERNAME','DB_PASSWORD'] as $required) if ($environment[$required] === '') throw new RuntimeException('MySQL session parameters unavailable');
        $pdo=new PDO('mysql:host='.$environment['DB_HOST'].';port='.$environment['DB_PORT'].';dbname='.$environment['DB_DATABASE'],$environment['DB_USERNAME'],$environment['DB_PASSWORD'],[PDO::ATTR_ERRMODE=>PDO::ERRMODE_EXCEPTION]);
        if ((string)$pdo->query('SELECT DATABASE()')->fetchColumn() !== $environment['DB_DATABASE']) throw new RuntimeException('MySQL validation database mismatch');
    } else throw new RuntimeException('unsupported Laravel database engine');
    $databaseVerified=true; $controls[]='database:connected';
    // This DevLoop-owned configuration prevents phpunit.xml(.dist) from the target from taking effect.
    $configuration=$reports.'/phpunit.xml';
    file_put_contents($configuration,'<?xml version="1.0" encoding="UTF-8"?><phpunit bootstrap="'.$application.'/vendor/autoload.php"><testsuites><testsuite name="DevLoop"><directory suffix="Test.php">'.$application.'/tests</directory></testsuite></testsuites></phpunit>');
    $command=['/opt/devloop-laravel-toolchain/vendor/bin/phpunit','--configuration',$configuration,'--log-junit',$junit];
    $process=proc_open($command,[1=>['pipe','w'],2=>['pipe','w']],$pipes,$application,$environment);
    if (!is_resource($process)) throw new RuntimeException('phpunit could not start');
    stream_set_blocking($pipes[1],false); stream_set_blocking($pipes[2],false); $stdoutPipe=$pipes[1]; $stderrPipe=$pipes[2]; $stdout=''; $stderr='';
    while ($pipes) { $read=array_values($pipes); $write=null; $except=null; if (@stream_select($read,$write,$except,1)===false) break;
      foreach ($read as $stream) { $chunk=stream_get_contents($stream); if ($chunk !== false) { if ($stream === $stdoutPipe && strlen($stdout)<MAX_OUTPUT_BYTES+REDACTION_OVERLAP_BYTES) $stdout.=substr($chunk,0,MAX_OUTPUT_BYTES+REDACTION_OVERLAP_BYTES-strlen($stdout)); if ($stream === $stderrPipe && strlen($stderr)<MAX_OUTPUT_BYTES+REDACTION_OVERLAP_BYTES) $stderr.=substr($chunk,0,MAX_OUTPUT_BYTES+REDACTION_OVERLAP_BYTES-strlen($stderr)); } }
      foreach ([1,2] as $descriptor) if (isset($pipes[$descriptor]) && feof($pipes[$descriptor])) { fclose($pipes[$descriptor]); unset($pipes[$descriptor]); }
    }
    $exit=proc_close($process);
    if (!is_file($junit)) throw new RuntimeException('JUnit report missing');
    if (filesize($junit) <= 0 || filesize($junit) > MAX_JUNIT_BYTES) throw new RuntimeException('JUnit report invalid');
    $raw=file_get_contents($junit); if ($raw === false || str_contains($raw,'<!DOCTYPE') || str_contains($raw,'<!ENTITY')) throw new RuntimeException('JUnit report invalid');
    $xml=new DOMDocument(); if (!$xml->loadXML($raw,LIBXML_NONET|LIBXML_COMPACT) || !in_array($xml->documentElement?->tagName,['testsuites','testsuite'],true)) throw new RuntimeException('JUnit report invalid');
    $xpath=new DOMXPath($xml); $cases=$xpath->query('//testcase');
    $counts=['tests'=>$cases?$cases->length:0,'failures'=>0,'errors'=>0,'skipped'=>0,'incomplete'=>0];
    if ($cases) foreach ($cases as $case) foreach (['failure'=>'failures','error'=>'errors','skipped'=>'skipped','incomplete'=>'incomplete'] as $tag=>$count) if ($case->getElementsByTagName($tag)->length) $counts[$count]++;
    if ($counts['tests']<=0) throw new RuntimeException('no PHPUnit test executed');
    foreach (['tests','failures','errors'] as $attribute) if ($xml->documentElement->hasAttribute($attribute) && (int)$xml->documentElement->getAttribute($attribute) < $counts[$attribute]) throw new RuntimeException('JUnit report counters are inconsistent');
    if ($exit===0&&!$counts['failures']&&!$counts['errors']&&!$counts['skipped']&&!$counts['incomplete']) $controls[]='phpunit:junit';
    else { emitProof($exit,$controls,[['control'=>'phpunit','message'=>'PHPUnit reported failures, errors, skipped or incomplete tests.']],$counts,$stdout,$stderr,'application-test',$databaseEngine,$databaseVerified,$junit); exit(1); }
    emitProof(0,$controls,[],$counts,$stdout,$stderr,'success',$databaseEngine,$databaseVerified,$junit);
} catch (Throwable $exception) {
    $category=(str_contains($exception->getMessage(),'SQLite')||str_contains($exception->getMessage(),'MySQL')||str_contains($exception->getMessage(),'database')) ? 'database-connection' : (str_contains($exception->getMessage(),'JUnit') ? 'junit-report' : 'workspace-preparation');
    emitProof(1,$controls,[['control'=>$category,'message'=>safeExcerpt($exception->getMessage())]],['tests'=>0,'failures'=>0,'errors'=>0,'skipped'=>0,'incomplete'=>0],'','',$category,$databaseEngine,$databaseVerified); exit(1);
} finally { removeTree($application); removeTree($reports); @unlink('/tmp/devloop-laravel.sqlite'); }
