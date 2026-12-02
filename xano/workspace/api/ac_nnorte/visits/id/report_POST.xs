query "visits/{id}/report" verb=POST {
  api_group = "ACNnorte"
  description = "Recebe o PDF do relatório da visita e salva em pdf_report_url."
  auth = "users"

  input {
    int id
    file report
  }

  stack {
    db.get visits {
      field_name = "id"
      field_value = $input.id
    } as $visit

    precondition ($visit != null) {
      error_type = "notfound"
      error = "Visita não encontrada."
    }

    storage.create_attachment {
      value = $input.report
      access = "public"
      filename = $input.report.name
    } as $report_file

    db.patch visits {
      field_name = "id"
      field_value = $input.id
      data = {pdf_report_url: $report_file, updated_at: "now"}
    } as $updated_visit
  }

  response = {id: $updated_visit.id, pdf_report_url: $updated_visit.pdf_report_url}
}
