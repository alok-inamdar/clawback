-- Fixture-only invoicing schema for the synthetic tenant.
-- Restored into a disposable database; never applied to the control store.

CREATE TABLE customers (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    email text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL
);

CREATE TABLE invoices (
    id uuid PRIMARY KEY,
    customer_id uuid NOT NULL REFERENCES customers(id),
    number text NOT NULL UNIQUE,
    issued_date date NOT NULL,
    currency char(3) NOT NULL CHECK (currency = 'USD'),
    total_cents bigint NOT NULL CHECK (total_cents >= 0),
    created_at timestamptz NOT NULL
);

CREATE TABLE documents (
    invoice_id uuid NOT NULL REFERENCES invoices(id),
    filename text NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (invoice_id, filename)
);

CREATE INDEX invoices_customer_id_idx ON invoices (customer_id);
CREATE INDEX documents_invoice_id_idx ON documents (invoice_id);
