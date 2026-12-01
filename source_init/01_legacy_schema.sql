-- Legacy core-banking / CRM schema, in the style of a system that started
-- life on Oracle: NUMBER(p) keys, CHAR(1) Y/N flags, abbreviated column
-- names, and PII stored in clear text.

create schema if not exists crm;

create table crm.branches (
    branch_id    numeric(6)    primary key,
    branch_nm    varchar(80)   not null,
    city         varchar(60),
    state_cd     char(2),
    opened_dt    date
);

create table crm.customers (
    cust_id      numeric(10)   primary key,
    first_nm     varchar(50)   not null,
    last_nm      varchar(50)   not null,
    ssn          char(11),
    dob          date,
    email        varchar(120),
    phone        varchar(20),
    addr_line1   varchar(120),
    city         varchar(60),
    state_cd     char(2),
    zip_cd       varchar(10),
    branch_id    numeric(6)    references crm.branches (branch_id),
    active_flg   char(1)       default 'Y' not null,
    created_dt   timestamp     not null,
    last_upd_dt  timestamp
);

create table crm.accounts (
    acct_id      numeric(12)   primary key,
    cust_id      numeric(10)   not null references crm.customers (cust_id),
    acct_type    varchar(10)   not null,
    acct_no      varchar(20)   not null unique,
    open_dt      date          not null,
    close_dt     date,
    balance_amt  numeric(14,2) not null,
    status_cd    char(1)       not null
);

create table crm.transactions (
    txn_id       numeric(15)   primary key,
    acct_id      numeric(12)   not null references crm.accounts (acct_id),
    txn_ts       timestamp     not null,
    txn_type     varchar(10)   not null,
    amount       numeric(14,2) not null,
    channel      varchar(10),
    merchant_nm  varchar(100),
    memo_txt     varchar(200)
);

create table crm.employees (
    emp_id       numeric(8)    primary key,
    branch_id    numeric(6)    references crm.branches (branch_id),
    full_nm      varchar(100)  not null,
    ssn          char(11),
    email        varchar(120),
    salary_amt   numeric(10,2),
    hire_dt      date,
    mgr_emp_id   numeric(8)    references crm.employees (emp_id)
);

create index ix_customers_branch on crm.customers (branch_id);
create index ix_accounts_cust on crm.accounts (cust_id);
create index ix_txn_acct_ts on crm.transactions (acct_id, txn_ts);
