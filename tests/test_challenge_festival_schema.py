import unittest

import alembic.autogenerate
import alembic.migration
import alembic.operations
import sqlalchemy

from npps4.system.challenge_festival import tables


class SchemaTests(unittest.TestCase):
    def test_migration_matches_models_and_preserves_existing_table(self):
        database = sqlalchemy.create_engine("sqlite://")
        self.addCleanup(database.dispose)
        with database.begin() as connection:
            connection.exec_driver_sql("create table preserved_player (id integer primary key, score integer)")
            connection.exec_driver_sql("insert into preserved_player values (1, 12345)")
            # Limit autogeneration to the CF metadata owned by this feature.
            context = alembic.migration.MigrationContext.configure(
                connection, opts={"include_name": lambda name, kind, parents: kind != "table" or name.startswith("cf_")}
            )
            migration = alembic.autogenerate.produce_migrations(context, tables.Base.metadata)
            operations = alembic.operations.Operations(context)

            def apply(operation: alembic.operations.ops.MigrateOperation) -> None:
                if isinstance(operation, alembic.operations.ops.OpContainer):
                    for child in operation.ops:
                        apply(child)
                else:
                    operations.invoke(operation)

            assert migration.upgrade_ops is not None
            apply(migration.upgrade_ops)
            diffs = alembic.autogenerate.compare_metadata(context, tables.Base.metadata)
            self.assertEqual(diffs, [])
            self.assertEqual(len(tables.Base.metadata.tables), 7)
            self.assertEqual(connection.exec_driver_sql("select score from preserved_player").scalar(), 12345)
