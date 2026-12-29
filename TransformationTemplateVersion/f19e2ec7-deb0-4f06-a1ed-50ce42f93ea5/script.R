# Description: Script for loading data from CSV files to a database
################## DEPENDENCIES ###########################
packages <- c("readr", "DBI", "RPostgres", "dbx", "RPostgreSQL", "jsonlite", "stringi", "httr", "curl")

# Function for installing packages if missing or dependencies are out of date
install_if_missing <- function(pkg) {
    if (!suppressWarnings(require(pkg, character.only = TRUE, quietly = TRUE))) {
        install.packages(pkg, quiet = TRUE, verbose = FALSE)
        if (!suppressWarnings(require(pkg, character.only = TRUE, quietly = TRUE))) {
            deps <- unlist(tools::package_dependencies(pkg, recursive = TRUE))
            if (length(deps) > 0) {
                suppressWarnings(update.packages(ask = FALSE, oldPkgs = deps, quiet = TRUE))
            }
        }
    }
    library(pkg, character.only = TRUE)
}

invisible(lapply(packages, install_if_missing))

################# ENVIRONMENT VARIABLES ################
Sys.setenv(CHUNK_SIZE = "100000")

################## PARAMETERS ###############################

if (Sys.getenv("HEADER") == "TRUE") {
    Sys.setenv(COL_NAMES = Sys.getenv("COL_NAMES_HEADER"))
} else {
    Sys.setenv(COL_NAMES = Sys.getenv("COL_NAMES_NOHEADER"))
}

connection_strings <- fromJSON(Sys.getenv("CONNECTION_STRINGS"))

################### CHECKS ###############################
if (Sys.getenv("COL_NAMES") == "CUSTOM" || Sys.getenv("COL_TYPES") == "CUSTOM") {
    parsed_json <- fromJSON(Sys.getenv("GRID_DATA"))

    # Order columns by COL_INDEX
    if ("COL_INDEX" %in% names(parsed_json)) {
        parsed_json <- parsed_json[order(as.numeric(parsed_json$COL_INDEX)), ]
    }

    # Exposed to process_col_names() which supports partial renaming via COL_INDEX.
    .GlobalEnv$parsed_grid <- parsed_json

    if (Sys.getenv("COL_NAMES") == "CUSTOM" && "CUSTOM_COL_NAMES" %in% names(parsed_json)) {
        names_str <- paste(parsed_json$CUSTOM_COL_NAMES[!is.na(parsed_json$CUSTOM_COL_NAMES)], collapse = ",")
        Sys.setenv(CUSTOM_COL_NAMES = names_str)
    }

    if (Sys.getenv("COL_TYPES") == "CUSTOM" && "CUSTOM_COL_TYPES" %in% names(parsed_json)) {
        parsed_col_types <- sapply(1:nrow(parsed_json), function(i) {
            col_type <- parsed_json$CUSTOM_COL_TYPES[i]
            col_type_format <- if ("CUSTOM_COL_TYPES_FORMAT" %in% names(parsed_json)) parsed_json$CUSTOM_COL_TYPES_FORMAT[i] else NA
            if (is.na(col_type)) {
                stop("COL_TYPES is set to CUSTOM but some CUSTOM_COL_TYPES is not set")
            }
            if (!is.na(col_type_format) && col_type %in% c("Date", "Time", "DateTime")) {
                col_type <- paste0(col_type, col_type_format)
            }
            return(col_type)
        })
        Sys.setenv(CUSTOM_COL_TYPES = paste(parsed_col_types, collapse = ","))
    }
}

if (Sys.getenv("COL_NAMES") == "CUSTOM") {
    if (Sys.getenv("CUSTOM_COL_NAMES") == "") {
        stop("COL_NAMES is set to CUSTOM but CUSTOM_COL_NAMES is not set")
    }
}

if (Sys.getenv("COL_TYPES") == "CUSTOM") {
    if (Sys.getenv("CUSTOM_COL_TYPES") == "") {
        stop("COL_TYPES is set to CUSTOM but CUSTOM_COL_TYPES is not set")
    }
}

if (Sys.getenv("LOADING_TYPE") == "URL") {
    file_url <- Sys.getenv("SOURCE_URI_URL")
} else if (Sys.getenv("LOADING_TYPE") == "FILE") {
    file_url <- Sys.getenv("SOURCE_URI_FILE")
} else if (Sys.getenv("LOADING_TYPE") == "SFTP") {
    file_url <- Sys.getenv("SOURCE_URI_SFTP")
} else {
    stop("not supported yet")
}

if (file_url == "" || is.null(file_url)) {
    stop("SOURCE_URI is not set")
}

if (Sys.getenv("FILE_PATH_COL") == "TRUE" && Sys.getenv("FILE_PATH_COL_NAME") == "") {
    stop("FILE_PATH_COL is set to TRUE but FILE_PATH_COL_NAME is not set")
}

if (Sys.getenv("FILE_NAME_COL") == "TRUE" && Sys.getenv("FILE_NAME_COL_NAME") == "") {
    stop("FILE_NAME_COL is set to TRUE but FILE_NAME_COL_NAME is not set")
}

if (Sys.getenv("ERROR_FILE_HANDLER") == "STORE" && Sys.getenv("ERROR_FILE_PATH") == "") {
    stop("ERROR_FILE_HANDLER is set to STORE but ERROR_FILE_PATH is not set")
}

if (Sys.getenv("WARNING_FILE_HANDLER") == "STORE" && Sys.getenv("WARNING_FILE_PATH") == "") {
    stop("WARNING_FILE_HANDLER is set to STORE but WARNING_FILE_PATH is not set")
}

if (Sys.getenv("COL_NAMES") == "CUSTOM" && Sys.getenv("MULTIPLE_FILES") == "STRUCTURED") {
    stop("CUSTOM COL_NAMES is not supported for STRUCTURED files")
}

if (Sys.getenv("COL_TYPES") == "CUSTOM" && Sys.getenv("MULTIPLE_FILES") == "STRUCTURED") {
    stop("CUSTOM COL_TYPES is not supported for STRUCTURED files")
}

if (Sys.getenv("SKIP") == "") {
    Sys.setenv(SKIP = 0)
}

if (Sys.getenv("MULTIPLE_FILES") == "STRUCTURED" && Sys.getenv("STRUCTURED_FILES") == "ONE_FILE") {
    Sys.setenv(STRUCTURED_ONE_FILE = "TRUE")
    if (Sys.getenv("IMPORT_FILE_NAME") == "") {
        stop("IMPORT_FILE_NAME is not set")
    }
} else {
    Sys.setenv(STRUCTURED_ONE_FILE = "FALSE")
}

if (Sys.getenv("MULTIPLE_FILES") == "STRUCTURED" && Sys.getenv("STRUCTURED_FILES") == "ALL_FILES") {
    Sys.setenv(STRUCTURED_ALL_FILES = "TRUE")
} else {
    Sys.setenv(STRUCTURED_ALL_FILES = "FALSE")
}

if (Sys.getenv("MULTIPLE_FILES") == "STRUCTURED" && Sys.getenv("STRUCTURED_FILES") == "FILES_MATCH_REGEX") {
    Sys.setenv(STRUCTURED_REGEX_FILES = "TRUE")
    if (Sys.getenv("FILES_REGEX") == "") {
        stop("FILES_REGEX is not set")
    }
} else {
    Sys.setenv(STRUCTURED_REGEX_FILES = "FALSE")
}

##################### FUNCTIONS ############################
# Look up the connection string for a given environment name (case-insensitive)
# inside the CONNECTION_STRINGS JSON.
get_connection_string <- function(env) {
    env <- tolower(env)
    connection_strings_lower <- tolower(names(connection_strings))
    if (!env %in% connection_strings_lower) {
        stop("The specified environment is not found in defined connection strings: ", env)
    }
    connection_strings[[which(connection_strings_lower == env)]]
}

encoding_recognition <- function(file) {
    if (Sys.getenv("SOURCE_ENCODING_TYPE") == "OWN") {
        encoding <- Sys.getenv("SOURCE_ENCODING")
    } else {
        encoding_info <- readr::guess_encoding(file, n_max = 10000)
        encoding <- encoding_info$encoding[1]
        print(paste("Selected encoding:", encoding))
        if (is.na(encoding) || !is.character(encoding) || length(encoding) != 1) {
            stop("Error: Unable to obtain a valid encoding for the file: ", file)
        }
    }
    return(encoding)
}

# Resolve column names for readr based on COL_NAMES mode.
# CUSTOM supports partial renaming via COL_INDEX (grid) — unspecified positions keep their original header name.
process_col_names <- function(first_row) {
    if (Sys.getenv("COL_NAMES") == "CUSTOM") {
        original_names <- names(first_row)
        total_cols <- ncol(first_row)

        if (exists("parsed_grid", envir = .GlobalEnv) &&
            "COL_INDEX" %in% names(.GlobalEnv$parsed_grid) &&
            "CUSTOM_COL_NAMES" %in% names(.GlobalEnv$parsed_grid)) {

            grid <- .GlobalEnv$parsed_grid
            grid <- grid[!is.na(grid$CUSTOM_COL_NAMES), ]

            col_names <- original_names
            for (j in 1:nrow(grid)) {
                idx <- as.integer(grid$COL_INDEX[j])
                if (!is.na(idx) && idx >= 1 && idx <= total_cols) {
                    col_names[idx] <- grid$CUSTOM_COL_NAMES[j]
                } else if (!is.na(idx)) {
                    warning(paste("COL_INDEX", idx, "is out of range (file has", total_cols, "columns). Skipping."))
                }
            }
        } else {
            # Fallback: legacy comma-separated full list (no grid).
            custom_col_names <- strsplit(Sys.getenv("CUSTOM_COL_NAMES"), ",")[[1]]
            if (length(custom_col_names) == total_cols) {
                col_names <- custom_col_names
            } else {
                stop("Error: Number of column names in CUSTOM_COL_NAMES does not match the number of columns in the file")
            }
        }
    } else if (Sys.getenv("COL_NAMES") == "FALSE") {
        # FALSE → readr auto-generates X1, X2, ...
        col_names <- FALSE
    } else {
        col_names <- names(first_row)
    }
    return(col_names)
}

# Build a readr col_types spec from a "Type1,Type2(format),…" string.
advanced_col_types <- function(col_names, col_types_string) {
    col_types_string <- gsub("\\s", "", col_types_string)
    col_types <- strsplit(col_types_string, ",")[[1]]
    if (length(col_types) != length(col_names)) {
        stop("Error: Number of column types in CUSTOM_COL_TYPES does not match the number of columns in the file")
    }
    date_format <- ""
    time_format <- ""
    datetime_format <- ""
    col_types <- lapply(col_types, function(type) {
        if (grepl("\\(", type)) {
            string <- type
            format_start <- regexpr("\\(", type)[1]
            format_end <- regexpr("\\)", type)[1]
            type <- substr(type, 1, format_start - 1)
            if (type == "Date") date_format <<- substr(string, format_start + 1, format_end - 1)
            if (type == "Time") time_format <<- substr(string, format_start + 1, format_end - 1)
            if (type == "DateTime") datetime_format <<- substr(string, format_start + 1, format_end - 1)
        }
        if (type == "Integer") {
            return(readr::col_integer())
        } else if (type == "Character") {
            return(readr::col_character())
        } else if (type == "Double") {
            return(readr::col_double())
        } else if (type == "Logical") {
            return(readr::col_logical())
        } else if (type == "Factor") {
            return(readr::col_factor())
        } else if (type == "Date") {
            return(readr::col_date(format = date_format))
        } else if (type == "Time") {
            return(readr::col_time(format = time_format))
        } else if (type == "DateTime") {
            return(readr::col_datetime(format = datetime_format))
        } else if (type == "Number") {
            return(readr::col_number())
        } else if (type == "Skip") {
            return(readr::col_skip())
        } else if (type == "Guess") {
            return(readr::col_guess())
        } else {
            stop("Unknown column type: ", type)
        }
    })
    names(col_types) <- col_names
    return(col_types)
}

process_col_types <- function(col_names) {
    if (Sys.getenv("COL_TYPES") == "CUSTOM") {
        advanced_col_types(col_names, Sys.getenv("CUSTOM_COL_TYPES"))
    } else {
        NULL
    }
}

# Parse a "host=…;Database=…;User Id=…;Password=…;Port=…" connection string.
transform_connection_string <- function(connection_string) {
    list(
        host = gsub(".*host=([^;]*).*", "\\1", connection_string),
        dbname = gsub(".*Database=([^;]*).*", "\\1", connection_string),
        user = gsub(".*User Id=([^;]*).*", "\\1", connection_string),
        password = gsub(".*Password=([^;]*).*", "\\1", connection_string),
        port = as.numeric(gsub(".*Port=([^;]*).*", "\\1", connection_string))
    )
}

connect_to_database <- function(connection_string) {
    parameters <- transform_connection_string(connection_string)
    tryCatch(
        {
            db_connection <- DBI::dbConnect(RPostgres::Postgres(),
                host = parameters$host,
                dbname = parameters$dbname,
                user = parameters$user,
                password = parameters$password,
                port = parameters$port
            )
            print("Connected to the database.")
            return(db_connection)
        },
        error = function(e) {
            message("Error occurred while connecting to the database.")
            message("Error message: ", conditionMessage(e))
            stop("Program halted due to an error in database connection.")
        }
    )
}

schema_create <- function(db_connection, schema_name) {
    query <- sprintf("SELECT schema_name FROM information_schema.schemata WHERE schema_name = '%s';", schema_name)
    schemas <- DBI::dbGetQuery(db_connection, query)
    if (nrow(schemas) <= 0) {
        print(sprintf("Creating schema %s", schema_name))
        DBI::dbExecute(db_connection, sprintf('CREATE SCHEMA IF NOT EXISTS "%s";', schema_name))
    }
}

# Read column names from an existing destination table (used for header-less UPDATE/UPSERT loads).
col_names_from_db <- function(connection_string, destination_schema, destination_table) {
    db_connection_destination <- connect_to_database(connection_string)

    destination_table <- DBI::Id(table = destination_table, schema = destination_schema)

    if (DBI::dbExistsTable(db_connection_destination, destination_table)) {
        schema_name <- destination_table@name["schema"]
        table_name <- destination_table@name["table"]
        query <- sprintf('SELECT * FROM "%s"."%s" LIMIT 0', schema_name, table_name)
        rs <- DBI::dbSendQuery(db_connection_destination, query)
        columns <- DBI::dbColumnInfo(rs)
        col_names <- columns$name
        DBI::dbClearResult(rs)
        DBI::dbDisconnect(db_connection_destination)
        return(col_names)
    } else {
        stop("Table", destination_schema, ".", destination_table, "does not exist. Raw data cannot be loaded without a header.")
    }
}

# Insert a chunk into the destination table according to UPDATE_STRATEGY.
# `pos == 1 && !print_executed` makes the strategy-announcement messages fire exactly once per run,
# even when read_delim_chunked calls back many times.
insert_data_to_db <- function(db_connection, destination_table, data_to_db, update_strategy, pos) {
    schema_name <- destination_table@name["schema"]
    table_name <- destination_table@name["table"]
    if (DBI::dbExistsTable(db_connection, destination_table)) {
        tryCatch(
            {
                if (update_strategy == "TRUNCATE") {
                    if (pos == 1 && !print_executed) {
                        print("TRUNCATE")
                        DBI::dbExecute(db_connection, sprintf('TRUNCATE TABLE "%s"."%s";', schema_name, table_name))
                        print_executed <<- TRUE
                    }
                    DBI::dbWriteTable(conn = db_connection, name = destination_table, value = as.data.frame(data_to_db), append = TRUE)
                } else if (update_strategy == "ADD") {
                    if (pos == 1 && !print_executed) {
                        print("APPEND")
                        print_executed <<- TRUE
                    }
                    DBI::dbWriteTable(conn = db_connection, name = destination_table, value = as.data.frame(data_to_db), append = TRUE)
                } else if (update_strategy == "DROP") {
                    if (pos == 1 && !print_executed) {
                        print("DROP")
                        DBI::dbRemoveTable(conn = db_connection, name = destination_table, cascade = FALSE)
                        print(paste("Table ", paste(schema_name, table_name, sep = "."), " dropped"))
                        print_executed <<- TRUE
                    }
                    DBI::dbWriteTable(conn = db_connection, name = destination_table, value = as.data.frame(data_to_db), append = TRUE)
                } else if (update_strategy == "UPDATE") {
                    if (pos == 1 && !print_executed) {
                        message("UPDATE")
                        print_executed <<- TRUE
                    }
                    col_id <- Sys.getenv("ID_COLUMN")
                    col_names <- colnames(data_to_db)
                    DBI::dbWriteTable(conn = db_connection, name = "temp_table", value = data_to_db, row.names = FALSE, overwrite = TRUE, temporary = TRUE)
                    update_expressions <- lapply(col_names[-1], function(col) {
                        sprintf('"%s" = tt."%s"', col, col)
                    })
                    set_clause <- paste(update_expressions, collapse = ", ")
                    update_query <- sprintf(
                        'UPDATE "%s"."%s" AS t SET %s FROM temp_table AS tt WHERE t."%s" = tt."%s";',
                        schema_name, table_name, set_clause, col_id, col_id
                    )
                    DBI::dbExecute(db_connection, update_query)
                    DBI::dbExecute(db_connection, "DROP TABLE temp_table;")
                } else {
                    # UPSERT
                    if (pos == 1 && !print_executed) {
                        print("UPDATE with INSERT")
                        print_executed <<- TRUE
                    }
                    col_id <- Sys.getenv("ID_COLUMN")
                    # dbx::dbxUpsert requires the ID column to have a UNIQUE constraint; add it once if missing.
                    query <- sprintf("SELECT constraint_name FROM information_schema.table_constraints WHERE table_schema = '%s' AND table_name = '%s' AND constraint_name = '%s_unique';", schema_name, table_name, col_id)
                    constraint_exists <- DBI::dbGetQuery(db_connection, query)
                    if (nrow(constraint_exists) == 0) {
                        DBI::dbExecute(db_connection, sprintf("ALTER TABLE \"%s\".\"%s\" ADD CONSTRAINT \"%s_unique\" UNIQUE (\"%s\");", schema_name, table_name, col_id, col_id))
                        print("Unique constraint added")
                    }
                    dbx::dbxUpsert(db_connection, destination_table, records = data_to_db, where_cols = col_id)
                }
            },
            error = function(e) {
                message("Error occurred while inserting data to the table: ", paste(schema_name, table_name, sep = "."))
                message("Error message: ", conditionMessage(e))
                stop("Program halted due to an error in data insertion.")
            }
        )
    } else {
        DBI::dbWriteTable(conn = db_connection, name = destination_table, value = as.data.frame(data_to_db))
        if (pos == 1) print_executed <<- TRUE
    }
}

handle_file_error <- function(file, e) {
    message("Error occurred while reading the file: ", file)
    message("Error message: ", conditionMessage(e))

    if (Sys.getenv("MULTIPLE_FILES") == "TRUE") {
        error_handler <- Sys.getenv("ERROR_FILE_HANDLER")
        error_directory <- Sys.getenv("ERROR_FILE_PATH")

        if (error_handler == "STOP") {
            stop("Program halted due to an error in data processing.")
        } else if (error_handler == "SKIP") {
            # "SCRIPT_WARNING:" prefix is consumed by the runner to classify the log line.
            message(paste0("SCRIPT_WARNING: Skipping file '", basename(file), "' due to the error reported above. Processing continues."))
            return(NULL)
        } else if (error_handler == "STORE") {
            if (!dir.exists(error_directory)) {
                dir.create(error_directory, recursive = TRUE)
            }
            error_file_path <- file.path(error_directory, basename(file))
            file.copy(file, error_file_path)
            message(paste0("SCRIPT_WARNING: File '", basename(file), "' copied to '", error_file_path, "' due to the error reported above. Processing continues."))
            return(NULL)
        }
    } else {
        stop("Transaction rolled back. No data inserted.")
    }
}

# Function to import and insert CSV files in chunks
# Relies on globals total_rows_processed / max_rows_reached (initialized below when N_MAX is finite)
# to enforce a script-wide row cap across multiple files.
import_csv_in_chunks <- function(file_to_import, db_connection, table_name, schema_name, col_names, col_types, encoding) {
    DBI::dbBegin(db_connection)

    tryCatch(
        {
            process_chunk_callback <- function(chunk_df, current_file_chunk_path_from_readr, chunk_pos) {
                problems_in_chunk <- readr::problems(chunk_df)
                if (nrow(problems_in_chunk) > 0) {
                    problem_summary_lines <- utils::capture.output(print(problems_in_chunk))
                    problem_summary <- paste(problem_summary_lines, collapse = "\n")
                    error_message <- paste(
                        "Parsing problems detected in file '", file_to_import, "' (chunk starting at row ", chunk_pos, "):\n",
                        problem_summary,
                        "\nStopping file processing due to parsing issues."
                    )
                    stop(error_message)
                }

                if (Sys.getenv("MULTIPLE_FILES") == "TRUE" || ((Sys.getenv("MULTIPLE_FILES") == "STRUCTURED") && Sys.getenv("STRUCTURED_FILES") != "ONE_FILE")) {
                    if (Sys.getenv("FILE_PATH_COL") == "TRUE") {
                        col_path_name <- Sys.getenv("FILE_PATH_COL_NAME")
                        chunk_df[[col_path_name]] <- dirname(current_file_chunk_path_from_readr)
                    }
                    if (Sys.getenv("FILE_NAME_COL") == "TRUE") {
                        col_file_name_val <- Sys.getenv("FILE_NAME_COL_NAME")
                        chunk_df[[col_file_name_val]] <- basename(current_file_chunk_path_from_readr)
                    }
                }

                n_max_env_val <- Sys.getenv("N_MAX", unset = "")
                current_n_max_limit_for_script <- if (n_max_env_val != "" && !is.na(suppressWarnings(as.numeric(n_max_env_val)))) {
                    as.numeric(n_max_env_val)
                } else {
                    Inf
                }

                if (current_n_max_limit_for_script != Inf) {
                    if (!exists("max_rows_reached", envir = .GlobalEnv)) assign("max_rows_reached", FALSE, envir = .GlobalEnv)
                    if (get("max_rows_reached", envir = .GlobalEnv)) {
                        stop("global_n_max_limit_stop_signal")
                    }
                    message(paste("\nProcessing chunk for file '", current_file_chunk_path_from_readr, "' starting at row:", chunk_pos))
                    if (!exists("total_rows_processed", envir = .GlobalEnv)) assign("total_rows_processed", 0, envir = .GlobalEnv)
                    
                    global_total_processed <- get("total_rows_processed", envir = .GlobalEnv)
                    rows_this_chunk <- nrow(chunk_df)
                    
                    if ((global_total_processed + rows_this_chunk) > current_n_max_limit_for_script) {
                        rows_to_take <- current_n_max_limit_for_script - global_total_processed
                        if (rows_to_take > 0) {
                            chunk_df <- chunk_df[1:rows_to_take, , drop = FALSE]
                        } else {
                            chunk_df <- chunk_df[0, , drop = FALSE]
                        }
                        assign("max_rows_reached", TRUE, envir = .GlobalEnv)
                        message(paste("Global n_max limit (", current_n_max_limit_for_script, ") reached. Processing partial/empty chunk of size ", nrow(chunk_df), " for file '", current_file_chunk_path_from_readr, "'.", sep=""))
                    }
                    assign("total_rows_processed", global_total_processed + nrow(chunk_df), envir = .GlobalEnv)
                } else {
                    message(paste("\nProcessing chunk for file '", current_file_chunk_path_from_readr, "' starting at row:", chunk_pos))
                }

                if (nrow(chunk_df) > 0) {
                    insert_data_to_db(db_connection, DBI::Id(table = table_name, schema = schema_name), chunk_df, Sys.getenv("UPDATE_STRATEGY"), chunk_pos)
                    message(paste(nrow(chunk_df), " rows inserted into the database from file '", current_file_chunk_path_from_readr, "'.", sep=""))
                }

                if (exists("max_rows_reached", envir = .GlobalEnv) && get("max_rows_reached", envir = .GlobalEnv)) {
                     stop("global_n_max_limit_stop_signal")
                }
            }

            process_chunk_wrapper_for_readr <- function(chunk_data_from_readr, pos_from_readr) {
                process_chunk_callback(chunk_data_from_readr, file_to_import, pos_from_readr)
            }
            
            skip_env_value <- Sys.getenv("SKIP", unset = "0")
            skip_integer_value <- tryCatch(as.integer(skip_env_value), warning = function(w) 0, error = function(e) 0)
            if (is.na(skip_integer_value) || skip_integer_value < 0) skip_integer_value <- 0

            readr::read_delim_chunked(
                file = file_to_import,
                delim = Sys.getenv("SOURCE_DELIM"),
                callback = readr::DataFrameCallback$new(process_chunk_wrapper_for_readr),
                chunk_size = as.integer(Sys.getenv("CHUNK_SIZE")),
                col_names = col_names,
                col_types = col_types,
                locale = if (!is.null(encoding) && nzchar(encoding)) readr::locale(encoding = encoding) else readr::default_locale(),
                comment = Sys.getenv("SOURCE_COMMENTS"),
                quote = Sys.getenv("SOURCE_QUOTE"),
                skip = skip_integer_value,
                trim_ws = TRUE
            )
            DBI::dbCommit(db_connection)
            message(paste("All chunks from file '", file_to_import, "' inserted successfully.", sep=""))
        },
        error = function(e) {
            if (conditionMessage(e) == "global_n_max_limit_stop_signal") {
                # N_MAX reached: data was inserted successfully, commit rather than rollback.
                DBI::dbCommit(db_connection)
                message(paste("Global n_max row limit reached. Transaction for file '", file_to_import, "' committed. Global rows processed: ", ifelse(exists("total_rows_processed", envir=.GlobalEnv), get("total_rows_processed", envir=.GlobalEnv), "N/A"), sep=""))
            } else {
                DBI::dbRollback(db_connection)
                handle_file_error(file_to_import, e)
            }
        },
        warning = function(w) {
            # readr warnings typically indicate unparseable rows — treat as file-level failure.
            DBI::dbRollback(db_connection)
            message(paste("Warning encountered during processing of file '", file_to_import, "', treating as critical error: ", conditionMessage(w), sep=""))
            custom_error_from_warning <- simpleError(paste("File processing stopped due to critical warning: ", conditionMessage(w)))
            handle_file_error(file_to_import, custom_error_from_warning)
        }
    )
}

# Function to download a file from FTP
download_from_ftp <- function(file_url, destfile, file_ext) {
    ftp_handle <- curl::new_handle()
    # Set the handle options for FTPS.
    curl::handle_setopt(ftp_handle, verbose = FALSE)
    curl::handle_setopt(ftp_handle, use_ssl = 1)
    curl::handle_setopt(ftp_handle, cainfo = "/etc/aas/certs/aas.crt")

    tryCatch(
        {
            curl::curl_fetch_disk(file_url, destfile, handle = ftp_handle)
            # Check if the file was downloaded
            if (file.exists(destfile)) {
                message("File was successfully downloaded: ", destfile)
                if (file_ext == "zip") {
                    unzip(destfile, exdir = "temp_data")
                    files <- list.files("temp_data", pattern = "\\.csv$", full.names = TRUE, recursive = TRUE)
                } else {
                    files <- destfile
                }
                return(files)
            } else {
                message("File download failed.")
                stop("Program halted due to an error in file download from ftp.")
            }
        },
        error = function(e) {
            message("Error downloading file: ", conditionMessage(e))
            stop("Program halted due to an error in file download from ftp.")
        }
    )
}

# ----------------------------- SFTP support -----------------------------
# Loads delimited files from an authenticated SFTP server. Supports three
# authentication methods: username+password, username+private key, and
# username+password+private key. Used when LOADING_TYPE == "SFTP".

.sftp_key_path <- NULL
.sftp_known_hosts <- NULL

sftp_auth_method <- function() toupper(Sys.getenv("SFTP_AUTH_METHOD", "PASSWORD"))

# Write the private key (pasted or downloaded from the File Manager) to a temp
# file with 0600 permissions, as libcurl/libssh2 needs a key file path.
sftp_prepare_key <- function() {
    if (toupper(Sys.getenv("SFTP_KEY_SOURCE", "PASTE")) == "FILE") {
        api_token <- Sys.getenv("API_TOKEN")
        if (api_token == "") stop("API_TOKEN is not set; required to download the key file from the File Manager.")
        key_url <- Sys.getenv("SFTP_PRIVATE_KEY_FILE")
        if (key_url == "") stop("SFTP_PRIVATE_KEY_FILE is not set.")
        key_path <- tempfile(fileext = ".key")
        h <- curl::new_handle()
        key_headers <- list(`X-Auth-Token` = api_token)
        env_id <- Sys.getenv("ENVIRONMENT_ID")
        if (env_id != "") key_headers$Environment <- env_id
        curl::handle_setheaders(h, .list = key_headers)
        if (file.exists("/etc/aas/certs/aas.crt")) curl::handle_setopt(h, cainfo = "/etc/aas/certs/aas.crt")
        curl::curl_fetch_disk(key_url, key_path, handle = h)
        if (!file.exists(key_path) || file.info(key_path)$size == 0) {
            stop("Failed to download the private key file from the File Manager.")
        }
    } else {
        key_text <- Sys.getenv("SFTP_PRIVATE_KEY")
        if (key_text == "") stop("SFTP_PRIVATE_KEY is empty but key authentication is selected.")
        # Normalise CRLF and guarantee a trailing newline (libssh2 is picky about this).
        key_text <- gsub("\r\n", "\n", key_text)
        if (!endsWith(key_text, "\n")) key_text <- paste0(key_text, "\n")
        key_path <- tempfile(fileext = ".key")
        writeLines(key_text, key_path, sep = "")
    }
    Sys.chmod(key_path, mode = "0600")
    key_path
}

# Configure SSH host-key verification on a handle.#
#   - SFTP_VERIFY_HOST=TRUE  + SFTP_HOST_FINGERPRINT: scan the server key, check its
#                              SHA256 fingerprint against the expected one, and only
#                              then trust it -> real verification.
#   - SFTP_VERIFY_HOST=TRUE  without a fingerprint: use the standard ~/.ssh/known_hosts.
#   - SFTP_VERIFY_HOST=FALSE: scan the server key and accept it (trust on first use).
sftp_setup_hostkey <- function(h) {
    verify <- toupper(Sys.getenv("SFTP_VERIFY_HOST", "FALSE")) == "TRUE"
    expected_fp <- trimws(Sys.getenv("SFTP_HOST_FINGERPRINT"))

    if (verify && expected_fp == "") {
        kh <- path.expand("~/.ssh/known_hosts")
        if (!file.exists(kh)) {
            stop("SFTP_VERIFY_HOST is TRUE but no host key is known. Provide an SFTP_HOST_FINGERPRINT (SHA256:...) or add the server to ~/.ssh/known_hosts.")
        }
        curl::handle_setopt(h, ssh_knownhosts = kh)
        return(invisible())
    }

    # Scan the server's host key once (reused across all transfers in this run).
    if (is.null(.sftp_known_hosts)) {
        host <- Sys.getenv("SFTP_HOST")
        port <- Sys.getenv("SFTP_PORT")
        if (port == "" || is.na(suppressWarnings(as.integer(port)))) port <- "22"
        kh <- file.path(tempdir(), "sftp_known_hosts")
        scan <- suppressWarnings(system2("ssh-keyscan", c("-p", port, "-T", "10", host), stdout = TRUE, stderr = FALSE))
        scan <- scan[nzchar(scan) & !grepl("^#", scan)]
        if (length(scan) == 0) {
            stop("Could not retrieve the host key from ", host, ":", port, " via ssh-keyscan. Is the host reachable?")
        }
        writeLines(scan, kh)

        # Strict verification: the scanned key must match the expected fingerprint.
        if (expected_fp != "") {
            if (!startsWith(expected_fp, "SHA256:")) expected_fp <- paste0("SHA256:", expected_fp)
            fp_lines <- suppressWarnings(system2("ssh-keygen", c("-l", "-f", kh), stdout = TRUE, stderr = FALSE))
            server_fps <- regmatches(fp_lines, regexpr("SHA256:[A-Za-z0-9+/=]+", fp_lines))
            if (!expected_fp %in% server_fps) {
                # Do not echo the server-presented key in the logs.
                stop("SFTP host key verification failed: the server's host key does not match the expected SFTP_HOST_FINGERPRINT.")
            }
            message("SFTP host key fingerprint verified: ", expected_fp)
        }
        .sftp_known_hosts <<- kh
    }
    curl::handle_setopt(h, ssh_knownhosts = .sftp_known_hosts)
    invisible()
}

# Build a curl handle configured for the chosen authentication method.
sftp_build_handle <- function(dirlist = FALSE) {
    method <- sftp_auth_method()
    h <- curl::new_handle()
    curl::handle_setopt(h, username = Sys.getenv("SFTP_USERNAME"))
    curl::handle_setopt(h, connecttimeout = 30L)
    if (method %in% c("PASSWORD", "PASSWORD_KEY")) {
        curl::handle_setopt(h, password = Sys.getenv("SFTP_PASSWORD"))
    }
    if (method %in% c("KEY", "PASSWORD_KEY")) {
        if (is.null(.sftp_key_path)) .sftp_key_path <<- sftp_prepare_key()
        curl::handle_setopt(h, ssh_private_keyfile = .sftp_key_path)
        passphrase <- Sys.getenv("SFTP_PRIVATE_KEY_PASSPHRASE")
        if (passphrase != "") curl::handle_setopt(h, keypasswd = passphrase)
    }
    sftp_setup_hostkey(h)
    if (dirlist) curl::handle_setopt(h, dirlistonly = 1L)
    h
}

sftp_build_url <- function(path) {
    host <- Sys.getenv("SFTP_HOST")
    port <- Sys.getenv("SFTP_PORT")
    if (port == "" || is.na(suppressWarnings(as.integer(port)))) port <- "22"
    absolute <- startsWith(path, "/")
    clean <- sub("^/+", "", path)
    prefix <- if (absolute) "/" else ""
    sprintf("sftp://%s:%s/%s%s", host, port, prefix, clean)
}

# List file names in a remote SFTP directory (non-recursive).
sftp_list_files <- function(dir_path) {
    if (!endsWith(dir_path, "/")) dir_path <- paste0(dir_path, "/")
    url <- sftp_build_url(dir_path)
    message("Listing remote SFTP directory: ", url)
    res <- curl::curl_fetch_memory(url, handle = sftp_build_handle(dirlist = TRUE))
    if (res$status_code >= 400) stop("Failed to list remote SFTP directory (status ", res$status_code, "): ", url)
    names <- unlist(strsplit(rawToChar(res$content), "\r?\n"))
    names <- names[nzchar(names)]
    names[!names %in% c(".", "..")]
}

# Download a single file from SFTP (and unzip if it is a zip archive).
download_from_sftp <- function(remote_path, destfile, file_ext) {
    url <- sftp_build_url(remote_path)
    message("Downloading from SFTP: ", url)
    tryCatch(
        {
            curl::curl_fetch_disk(url, destfile, handle = sftp_build_handle())
            if (!file.exists(destfile) || file.info(destfile)$size == 0) {
                stop("Downloaded file is missing or empty.")
            }
            message("File was successfully downloaded: ", destfile)
            if (file_ext == "zip") {
                unzip(destfile, exdir = "temp_data")
                list.files("temp_data", pattern = "\\.csv$", full.names = TRUE, recursive = TRUE)
            } else {
                destfile
            }
        },
        error = function(e) {
            message("Error downloading file: ", conditionMessage(e))
            stop("Program halted due to an error in file download from sftp.")
        }
    )
}

# Download every .csv file from a remote SFTP directory into temp_data and
# return the local file paths.
download_dir_from_sftp <- function(remote_dir) {
    names <- sftp_list_files(remote_dir)
    names <- names[grepl("\\.csv$", names, ignore.case = TRUE)]
    if (length(names) == 0) stop("No .csv files found in the remote SFTP directory: ", remote_dir)
    if (!dir.exists("temp_data")) dir.create("temp_data")
    base_dir <- if (endsWith(remote_dir, "/")) remote_dir else paste0(remote_dir, "/")
    local_files <- character(0)
    for (nm in names) {
        dest <- file.path("temp_data", nm)
        tryCatch(
            curl::curl_fetch_disk(sftp_build_url(paste0(base_dir, nm)), dest, handle = sftp_build_handle()),
            error = function(e) stop("Error downloading '", nm, "' from SFTP: ", conditionMessage(e))
        )
        local_files <- c(local_files, dest)
    }
    local_files
}

# Downloads a file via GET using X-Auth-Token from API_TOKEN.
download_with_auth <- function(url) {
    auth_value <- Sys.getenv("API_TOKEN")
    if (auth_value == "") {
        stop("Environment variable API_TOKEN is not set")
    }
    auth_headers <- c(`X-Auth-Token` = auth_value)
    env_id <- Sys.getenv("ENVIRONMENT_ID")
    if (env_id != "") {
        auth_headers <- c(auth_headers, Environment = env_id)
    } else {
        message("ENVIRONMENT_ID is not set, Environment header omitted")
    }
    message("Downloading: ", url)
    dest_file <- tempfile()
    result <- tryCatch({
        ca_cert <- "/etc/aas/certs/aas.crt"
        ssl_config <- if (file.exists(ca_cert)) httr::config(cainfo = ca_cert) else httr::config()
        response <- httr::GET(
            url,
            ssl_config,
            httr::add_headers(.headers = auth_headers),
            httr::timeout(60)
        )
        status <- httr::status_code(response)
        message("HTTP status: ", status)
        if (status >= 200 && status < 300) {
            writeBin(httr::content(response, "raw"), dest_file)
            TRUE
        } else {
            body_text <- tryCatch(httr::content(response, "text", encoding = "UTF-8"), error = function(e) "<cannot decode>")
            message("Response body: ", substr(body_text, 1, 500))
            FALSE
        }
    }, error = function(e) {
        message("Error during HTTP request: ", e$message)
        FALSE
    })
    if (!isTRUE(result) || !file.exists(dest_file) || file.info(dest_file)$size == 0) {
        stop(paste("File download failed from URL:", url))
    }
    return(dest_file)
}

################# MAIN ##########################

####################### DATA LOADING ########################

if (Sys.getenv("MULTIPLE_FILES") == "TRUE" || Sys.getenv("MULTIPLE_FILES") == "STRUCTURED") {
    if (Sys.getenv("LOADING_TYPE") == "URL") {
        if (startsWith(file_url, "http://") || startsWith(file_url, "https://")) {
            if (!endsWith(file_url, ".zip")) {
                stop("Only ZIP files are supported via URL for MULTIPLE_FILES")
            }
            download.file(file_url, destfile = "data.zip")
            unzip("data.zip", exdir = "temp_data")
            files <- list.files("temp_data", pattern = "\\.csv$", full.names = TRUE, recursive = TRUE)
        } else if (startsWith(file_url, "ftp://") || startsWith(file_url, "ftps://")) {
            if (!endsWith(file_url, ".zip")) {
                stop("Only ZIP files are supported via URL for MULTIPLE_FILES")
            }
            files <- download_from_ftp(file_url, "downloaded_data.zip", "zip")
        } else {
            stop("Error: LOADING_TYPE is set to URL but SOURCE_URI is not a valid URL")
        }
    } else if (Sys.getenv("LOADING_TYPE") == "SFTP") {
        # SFTP multiple files: either a .zip archive (downloaded and unzipped)
        # or a directory whose .csv files are all downloaded.
        if (endsWith(file_url, ".zip")) {
            files <- download_from_sftp(file_url, "downloaded_data.zip", "zip")
        } else {
            files <- download_dir_from_sftp(file_url)
        }
        if (length(files) == 0) {
            stop("Error: No CSV files found in the SFTP source")
        }
    } else {
        downloaded <- download_with_auth(file_url)
        if (endsWith(file_url, ".zip")) {
            unzip(downloaded, exdir = "temp_data")
            files <- list.files("temp_data", pattern = "\\.csv$", full.names = TRUE, recursive = TRUE)
        } else {
            files <- downloaded
        }
        if (length(files) == 0) {
            stop("Error: No CSV files found in the downloaded archive")
        }
    }
} else {
    if (Sys.getenv("LOADING_TYPE") == "URL") {
        if (startsWith(file_url, "http://") || startsWith(file_url, "https://")) {
            downloaded_file <- "downloaded_file.csv"
            download.file(file_url, destfile = downloaded_file)
            files <- downloaded_file
        } else if (startsWith(file_url, "ftp://") || startsWith(file_url, "ftps://")) {
            files <- download_from_ftp(file_url, "downloaded_file.csv", "csv")
        } else {
            stop("Error: LOADING_TYPE is set to URL but SOURCE_URI is not a valid URL")
        }
    } else if (Sys.getenv("LOADING_TYPE") == "SFTP") {
        files <- download_from_sftp(file_url, "downloaded_file.csv", "csv")
    } else {
        files <- download_with_auth(file_url)
    }
}

# Pick exactly one file out of a multi-file source by configured name.
if (Sys.getenv("STRUCTURED_ONE_FILE") == "TRUE") {
    file_name <- paste0(Sys.getenv("IMPORT_FILE_NAME"), ".csv")
    files <- files[basename(files) == file_name]
    if (length(files) == 0) {
        stop("Error: No file from directory matching the pattern: ", file_name)
    }
    # From here on a single file is processed, so downstream branches take the single-file path.
    Sys.setenv(MULTIPLE_FILES = "FALSE")
}

if (Sys.getenv("STRUCTURED_REGEX_FILES") == "TRUE") {
    user_regex <- Sys.getenv("FILES_REGEX")
    is_valid_regex <- tryCatch({
        grepl(user_regex, "test_string")
        TRUE
    }, error = function(e) {
        FALSE
    })

    if (!is_valid_regex) {
        stop("Error: The provided regex is invalid: ", user_regex)
    }
    files <- files[grepl(user_regex, basename(files))]
    if (length(files) == 0) {
        stop("Error: No CSV files found matching the regex: ", user_regex)
    }
}

print("Data loaded")

####################### DATA PROCESSING ########################

n_max <- as.integer(Sys.getenv("N_MAX"))
n_max <- ifelse(is.na(n_max), Inf, n_max)
if (n_max != Inf) {
    total_rows_processed <- 0
    max_rows_reached <- FALSE
}

invisible(gc())

# Resolve destination connection string.
if (Sys.getenv("DESTINATION_ENVIRONMENT") == "CHOOSE") {
    dest_env <- Sys.getenv("DESTINATION_ENVIRONMENT_CHOICE")
    if (dest_env == "") {
        stop("Destination environment name is empty.")
    }
    conn_string <- get_connection_string(dest_env)
} else {
    conn_string <- Sys.getenv("CONNECTION_STRING")
}
if (is.null(conn_string) || conn_string == "") {
    stop("Destination connection string is empty.")
}
db_connection_destination <- connect_to_database(conn_string)

print("Connected to database")

# Portability: "Use the transformation's own schema" means the destination follows the transformation
# itself. DATABASE_SCHEMA is run metadata (the schema the transformation lives
# in), so a project exported to another environment keeps working without anyone
# editing the form. Resolved once here and written back into DESTINATION_SCHEMA,
# so every read further down sees the resolved value.
if (Sys.getenv("NEW_TABLE") == "CURRENT") {
    .current_schema <- trimws(Sys.getenv("DATABASE_SCHEMA"))
    if (.current_schema == "") {
        stop(paste("The schema of this transformation is not available",
                   "(DATABASE_SCHEMA is empty), so it cannot be used as the",
                   "destination. Pick or name a schema instead."))
    }
    Sys.setenv(DESTINATION_SCHEMA = .current_schema)
    print(paste0("Writing into the schema of this transformation: ", .current_schema))
    # The table name has its own form field in this mode, so it is not wiped by the hidden "Select table" field
    if (Sys.getenv("DESTINATION_TABLE_CURRENT") != "") {
        Sys.setenv(DESTINATION_TABLE = trimws(Sys.getenv("DESTINATION_TABLE_CURRENT")))
    }
}

if (Sys.getenv("NEW_TABLE") == "TRUE") {
    schema_create(db_connection_destination, Sys.getenv("DESTINATION_SCHEMA"))
}

# Global flag ensures update-strategy announcements (TRUNCATE/DROP/UPDATE/…) are logged
# once per run, not once per chunk.
.GlobalEnv$print_executed <- FALSE

if (Sys.getenv("STRUCTURED_ALL_FILES") == "TRUE") {
    is_first_iteration <- TRUE
    for (i in seq_along(files)) {
        file <- files[i]
        .GlobalEnv$print_executed <- FALSE
        if (Sys.getenv("HEADER") == "TRUE" && !is_first_iteration) {
            Sys.setenv(SKIP = as.integer(Sys.getenv("SKIP")) - 1)
        }
        encoding_first_file <- encoding_recognition(file)
        first_row <- readr::read_delim(file, delim = Sys.getenv("SOURCE_DELIM"), n_max = 1, name_repair = "unique_quiet", skip = as.integer(Sys.getenv("SKIP")), locale = readr::locale(encoding = encoding_first_file), show_col_types = FALSE)
        if ((Sys.getenv("HEADER") == "FALSE") && ((Sys.getenv("COL_NAMES_NOHEADER") == "TRUE"))) {
            if (Sys.getenv("UPDATE_STRATEGY") == "UPDATE" || Sys.getenv("UPDATE_STRATEGY") == "UPSERT") {
                col_names <- col_names_from_db(conn_string, Sys.getenv("DESTINATION_SCHEMA"), Sys.getenv("DESTINATION_TABLE"))
            } else {
                stop("COL_NAMES_NOHEADER is set to TRUE but UPDATE_STRATEGY is not set to UPDATE or UPSERT.")
            }
        } else {
            col_names <- process_col_names(first_row)
        }
        col_types <- process_col_types(col_names)
        if (Sys.getenv("HEADER") == "TRUE") {
            is_first_iteration <- FALSE
            Sys.setenv(SKIP = as.integer(Sys.getenv("SKIP")) + 1)
        }
        name <- sub("\\.csv$", "", basename(file))
        prefix <- Sys.getenv("TABLE_NAME_PREFIX")
        table_name <- if (prefix == "") name else paste0(prefix, name)
        if (Sys.getenv("UPDATE_STRATEGY") == "UPDATE" || Sys.getenv("UPDATE_STRATEGY") == "UPSERT") {
            update_cols <- unlist(strsplit(Sys.getenv("ID_COLUMN_MULTIPLE"), ","))
            if (length(update_cols) != length(files)) {
                stop("Number of columns in ID_COLUMN_MULTIPLE does not match the number of files")
            }
            Sys.setenv(ID_COLUMN = update_cols[i])
        }
        print(paste("Started processing file:", basename(file)))
        import_csv_in_chunks(file, db_connection_destination, table_name, Sys.getenv("DESTINATION_SCHEMA"), col_names, col_types, encoding_first_file)
    }
} else {
    encoding_first_file <- encoding_recognition(files[1])

    initial_skip <- as.integer(Sys.getenv("SKIP"))
    lines_read_for_header <- readLines(files[1], n = initial_skip + 1, encoding = encoding_first_file, warn = FALSE)

    if (length(lines_read_for_header) < initial_skip + 1) {
        stop(paste0("File '", basename(files[1]), "' does not have enough lines (expected at least ", initial_skip + 1, ", got ", length(lines_read_for_header), ") to read the header after skipping ", initial_skip, " lines."))
    }
    first_line_from_file <- lines_read_for_header[initial_skip + 1]

    # Force header to UTF-8 so readr parses column names consistently regardless of source encoding.
    header_as_utf8 <- iconv(first_line_from_file, from = encoding_first_file, to = "UTF-8", sub = "byte")

    if (is.na(header_as_utf8)) {
        stop(paste0("Failed to convert the header line of file '", basename(files[1]), "' to UTF-8. Detected source encoding: '", encoding_first_file, "'. Original header content: '", first_line_from_file, "'"))
    }

    # Strip a leading '#' if the header is a comment-style line (common in exported CSVs).
    processed_header_line <- gsub("^#\\s*", "", header_as_utf8)

    # Parse the pre-extracted header string (I()) rather than re-reading the file,
    # so the manual skip logic above stays authoritative.
    first_row <- readr::read_delim(
        I(processed_header_line),
        delim = Sys.getenv("SOURCE_DELIM"),
        n_max = 0,
        col_names = TRUE,
        name_repair = "unique_quiet",
        locale = readr::locale(encoding = "UTF-8"),
        show_col_types = FALSE
    )

    # No header but COL_NAMES_NOHEADER=TRUE → reuse existing table columns (raw update/upsert).
    if ((Sys.getenv("HEADER") == "FALSE") && ((Sys.getenv("COL_NAMES_NOHEADER") == "TRUE"))) {
        if (Sys.getenv("UPDATE_STRATEGY") == "UPDATE" || Sys.getenv("UPDATE_STRATEGY") == "UPSERT") {
            col_names <- col_names_from_db(conn_string, Sys.getenv("DESTINATION_SCHEMA"), Sys.getenv("DESTINATION_TABLE"))
        } else {
            stop("COL_NAMES_NOHEADER is set to TRUE but UPDATE_STRATEGY is not set to UPDATE or UPSERT.")
        }
    } else {
        col_names <- process_col_names(first_row)
    }
    col_types <- process_col_types(col_names)
    if (Sys.getenv("HEADER") == "TRUE") {
        Sys.setenv(SKIP = as.integer(Sys.getenv("SKIP")) + 1)
    }
    for (file in files) {
        print(paste("Started processing file:", basename(file)))
        import_csv_in_chunks(file, db_connection_destination, Sys.getenv("DESTINATION_TABLE"), Sys.getenv("DESTINATION_SCHEMA"), col_names, col_types, encoding_first_file)
    }
}
print("Data processed")

if (Sys.getenv("WORKFLOW_ID") != "") {
    run_data_dir <- Sys.getenv("TEMPORARY_RUN_FOLDER", unset = "/run-data")
    if (run_data_dir == "") run_data_dir <- "/run-data"
    rdata_filename <- paste0("RDATA_", Sys.getenv("TRANSFORMATION_ID"), ".RData")
    local_dir <- file.path(
        run_data_dir,
        paste0("workflow_", Sys.getenv("WORKFLOW_ID"), "_", Sys.getenv("WORKFLOW_RUN_ID"))
    )
    if (!dir.exists(local_dir)) dir.create(local_dir, recursive = TRUE)
    save.image(file.path(local_dir, rdata_filename))
    message("[OK] Data saved to: ", file.path(local_dir, rdata_filename))
}

tryCatch(
    {
        DBI::dbDisconnect(db_connection_destination)
        print("Disconnected from database")
    },
    error = function(e) {
        print("Error while disconnecting from database")
        print(e)
    }
)

unlink("temp_data", recursive = TRUE)
if (!is.null(.sftp_key_path) && file.exists(.sftp_key_path)) unlink(.sftp_key_path)
print("OK")
invisible(gc())