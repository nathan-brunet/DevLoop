"""Opt-in end-to-end checks for the fixed Laravel PHPUnit runner.

They deliberately use TestRunner rather than a hand-written Docker command.
Run only after manually rebuilding the trusted local Laravel image.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path

from devloop.docker_runner import DockerOptions
from devloop.laravel import LARAVEL_API_PROFILE_IDENTIFIER
from devloop.test_runner import TestRunner, TestStatus, project_fingerprint


_ENABLED = os.environ.get("DEVLOOP_DOCKER_INTEGRATION") == "1"
_LARAVEL_IMAGE = os.environ.get("DEVLOOP_LARAVEL_API_IMAGE", "devloop-laravel-api:local")
_MYSQL_IMAGE = os.environ.get("DEVLOOP_MYSQL_84_IMAGE", "mysql:8.4")


def _write_fixture(project: Path, *, failing: bool = False, empty: bool = False,
                   conflicting_phpunit: bool = False) -> None:
    """Write a small Laravel API fixture; its lock is copied from DevLoop trust data."""
    repo = Path(__file__).resolve().parents[1]
    for name in ("composer.json", "composer.lock"):
        shutil.copyfile(repo / "docker" / "laravel-api" / "toolchain" / name, project / name)
    files = {
        "artisan": "#!/usr/bin/env php\n<?php require __DIR__.'/vendor/autoload.php';\n",
        "bootstrap/app.php": (
            "<?php\n"
            "use Illuminate\\Foundation\\Application;\n"
            "use Illuminate\\Foundation\\Configuration\\Middleware;\n"
            "use Illuminate\\Foundation\\Configuration\\Exceptions;\n"
            "return Application::configure(basePath: dirname(__DIR__))\n"
            "    ->withRouting(\n"
            "        api: __DIR__.'/../routes/api.php',\n"
            "        health: '/up',\n"
            "    )\n"
            "    ->withMiddleware(function (Middleware $middleware): void {})\n"
            "    ->withExceptions(function (Exceptions $exceptions): void {})\n"
            "    ->create();\n"
        ),
        "public/index.php": "<?php\nrequire __DIR__.'/../vendor/autoload.php';\n",
        "config/app.php": "<?php return ['key'=>env('APP_KEY'),'env'=>env('APP_ENV','testing'),'debug'=>false];\n",
        "config/database.php": "<?php return ['default'=>env('DB_CONNECTION','sqlite'),'connections'=>['sqlite'=>['driver'=>'sqlite','database'=>env('DB_DATABASE'),'foreign_key_constraints'=>true],'mysql'=>['driver'=>'mysql','host'=>env('DB_HOST'),'port'=>env('DB_PORT'),'database'=>env('DB_DATABASE'),'username'=>env('DB_USERNAME'),'password'=>env('DB_PASSWORD')]]];\n",
        "routes/api.php": (
            "<?php\nuse App\\Models\\Item; use Illuminate\\Http\\Request; use Illuminate\\Support\\Facades\\Route;\n"
            "Route::get('/items', fn()=>Item::query()->orderBy('id')->get());\n"
            "Route::get('/items/{item}', fn(Item $item)=>$item);\n"
            "Route::post('/items', function(Request $request){$data=$request->validate(['name'=>['required','string','max:120'],'done'=>['required','boolean']]); return response()->json(Item::create($data),201);});\n"
            "Route::patch('/items/{item}', function(Request $request, Item $item){$data=$request->validate(['name'=>['sometimes','required','string','max:120'],'done'=>['sometimes','boolean']]); $item->update($data); return $item->fresh();});\n"
            "Route::delete('/items/{item}', function(Item $item){$item->delete(); return response()->noContent();});\n"
        ),
        "app/Models/Item.php": "<?php namespace App\\Models; use Illuminate\\Database\\Eloquent\\Model; use Illuminate\\Database\\Eloquent\\Factories\\HasFactory; class Item extends Model { use HasFactory; protected $fillable=['name','done']; protected $casts=['done'=>'boolean']; }\n",
        "database/migrations/2026_01_01_000000_create_items_table.php": "<?php use Illuminate\\Database\\Migrations\\Migration; use Illuminate\\Database\\Schema\\Blueprint; use Illuminate\\Support\\Facades\\Schema; return new class extends Migration { public function up():void { Schema::create('items',function(Blueprint $t):void {$t->id();$t->string('name');$t->boolean('done')->default(false);$t->timestamps();}); } public function down():void { Schema::dropIfExists('items'); } };\n",
        "database/factories/ItemFactory.php": "<?php namespace Database\\Factories; use App\\Models\\Item; use Illuminate\\Database\\Eloquent\\Factories\\Factory; class ItemFactory extends Factory { protected $model=Item::class; public function definition():array{return ['name'=>$this->faker->unique()->words(2,true),'done'=>false];} }\n",
        "database/seeders/DatabaseSeeder.php": "<?php namespace Database\\Seeders; use App\\Models\\Item; use Illuminate\\Database\\Seeder; class DatabaseSeeder extends Seeder { public function run():void { Item::factory()->create(['name'=>'seeded item','done'=>true]); } }\n",
        "tests/TestCase.php": (
            "<?php\n"
            "namespace Tests;\n"
            "use Illuminate\\Foundation\\Testing\\TestCase as BaseTestCase;\n"
            "use Illuminate\\Contracts\\Console\\Kernel;\n"
            "abstract class TestCase extends BaseTestCase {\n"
            "    public function createApplication() {\n"
            "        $app = require __DIR__.'/../bootstrap/app.php';\n"
            "        $app->make(Kernel::class)->bootstrap();\n"
            "        return $app;\n"
            "    }\n"
            "}\n"
        ),
        "tests/Feature/ApiTest.php": "<?php namespace Tests\\Feature; use App\\Models\\Item; use Database\\Seeders\\DatabaseSeeder; use Illuminate\\Foundation\\Testing\\RefreshDatabase; use Illuminate\\Support\\Facades\\DB; use Illuminate\\Support\\Facades\\Schema; use Tests\\TestCase; class ApiTest extends TestCase { use RefreshDatabase; public function test_crud_json_validation_factory_seeder_and_connection():void { self::assertTrue(Schema::hasTable('items')); self::assertSame(env('DB_CONNECTION'),config('database.default')); self::assertSame(env('DB_DATABASE'),DB::connection()->getDatabaseName()); if(config('database.default')==='sqlite'){self::assertSame(1,(int)DB::selectOne('PRAGMA foreign_keys')->foreign_keys);} $this->seed(DatabaseSeeder::class); $factory=Item::factory()->create(['name'=>'factory item']); $this->assertDatabaseHas('items',['name'=>'factory item']); $this->getJson('/api/items')->assertOk()->assertJsonFragment(['name'=>'seeded item']); $created=$this->postJson('/api/items',['name'=>'created item','done'=>false])->assertCreated()->json(); $this->assertDatabaseHas('items',['id'=>$created['id'],'name'=>'created item']); $this->getJson('/api/items/'.$created['id'])->assertOk()->assertJsonPath('name','created item'); $this->patchJson('/api/items/'.$created['id'],['done'=>true])->assertOk()->assertJsonPath('done',true); $this->assertDatabaseHas('items',['id'=>$created['id'],'done'=>1]); $this->deleteJson('/api/items/'.$created['id'])->assertNoContent(); $this->assertDatabaseMissing('items',['id'=>$created['id']]); $this->assertNotNull($factory->id); } public function test_invalid_and_missing_resources():void { $this->postJson('/api/items',['done'=>'no'])->assertUnprocessable(); $this->getJson('/api/items/999999')->assertNotFound(); } }\n",
        "tests/Unit/ExampleTest.php": "<?php namespace Tests\\Unit; use PHPUnit\\Framework\\TestCase; class ExampleTest extends TestCase { public function test_unit():void { self::assertTrue(true); } }\n",
    }
    for relative, content in files.items():
        if empty and relative in {"tests/Feature/ApiTest.php", "tests/Unit/ExampleTest.php"}:
            continue
        if failing and relative == "tests/Unit/ExampleTest.php":
            content = content.replace("assertTrue(true)", "assertTrue(false)")
        path = project / relative; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(content, encoding="utf-8")
    if conflicting_phpunit:
        (project / "phpunit.xml").write_text(
            '<phpunit bootstrap="project-controlled.php"><php><env name="DB_CONNECTION" value="invalid"/></php></phpunit>',
            encoding="utf-8")


@unittest.skipUnless(_ENABLED, "set DEVLOOP_DOCKER_INTEGRATION=1 to run Laravel application integration")
class LaravelPhpunitDockerIntegrationTests(unittest.TestCase):
    def _run(self, engine: str, *, failing: bool = False, empty: bool = False,
             conflicting_phpunit: bool = False, project: Path | None = None):
        temporary = tempfile.TemporaryDirectory() if project is None else nullcontext(project)
        with temporary as directory:
            project = Path(directory) / "api" if project is None else Path(directory)
            if not project.exists():
                project.mkdir()
            if not (project / ".git").exists():
                _write_fixture(project, failing=failing, empty=empty, conflicting_phpunit=conflicting_phpunit)
            
                subprocess.run(
                ["git", "init", "--quiet"],
                cwd=project,
                check=True,
                capture_output=True,
            )

                subprocess.run(
                ["git", "add", "--all"],
                cwd=project,
                check=True,
                capture_output=True,
            )

                subprocess.run(
                [
                    "git",
                    "-c", "user.name=DevLoop Integration",
                    "-c", "user.email=integration@example.invalid",
                    "-c", "commit.gpgsign=false",
                    "commit",
                    "--quiet",
                    "-m", "test: initialize Laravel integration fixture",
                ],
                cwd=project,
                check=True,
                capture_output=True,
            )

            before = project_fingerprint(project)
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project, check=True, text=True,
                                  capture_output=True).stdout.strip()
            
            report = TestRunner().run_preset(project, LARAVEL_API_PROFILE_IDENTIFIER, backend="docker",
                docker_options=DockerOptions(_LARAVEL_IMAGE), allow_local_execution=False, allow_docker_execution=True,
                laravel_database_engine=engine, mysql_image=_MYSQL_IMAGE if engine == "mysql" else None, timeout_seconds=120)

            print(f"\nValidation status: {report.status}")
            print(f"Tests run: {report.tests_run}")
            print(f"Report path: {report.paths.report}")

            if not failing and not empty:
                self.assertEqual(
                    report.status, 
                    TestStatus.PASSED, 
                    msg=f"Validation report: {report.paths.report}",
                )
                
                self.assertEqual(report.database_engine, engine)
                self.assertEqual(report.cleanup, "removed")
            self.assertEqual(before, project_fingerprint(project))
            self.assertEqual(head, subprocess.run(["git", "rev-parse", "HEAD"], cwd=project, check=True,
                                                   text=True, capture_output=True).stdout.strip())
            self.assertEqual("", subprocess.run(["git", "status", "--porcelain"], cwd=project, check=True,
                                                  text=True, capture_output=True).stdout)
            return report

    def test_laravel_api_sqlite(self) -> None: self._run("sqlite")
    def test_laravel_api_mysql(self) -> None: self._run("mysql")
    def test_two_sqlite_validations_are_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "api"; project.mkdir(); _write_fixture(project)
            first = self._run("sqlite", project=project); second = self._run("sqlite", project=project)
        self.assertEqual(first.status, TestStatus.PASSED); self.assertEqual(second.status, TestStatus.PASSED)
        self.assertNotEqual(first.run_id, second.run_id)
    def test_failed_phpunit_and_empty_suite_are_rejected(self) -> None:
        failed = self._run("sqlite", failing=True); empty = self._run("sqlite", empty=True)
        self.assertEqual(failed.status, TestStatus.FAILED); self.assertGreater(failed.tests_run or 0, 0)
        self.assertNotEqual(empty.status, TestStatus.PASSED)
    def test_project_phpunit_configuration_cannot_redirect_validation(self) -> None:
        report = self._run("sqlite", conflicting_phpunit=True)
        self.assertEqual(report.status, TestStatus.PASSED); self.assertEqual(report.database_engine, "sqlite")
