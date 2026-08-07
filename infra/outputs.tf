output "instance_public_ip" {
  description = "Point the A record here, and put it in deploy/.env as the SSH target."
  value       = oci_core_instance.app.public_ip
}

output "instance_ocid" {
  description = "Needed by infra/import.sh and by any OCI CLI call against the box."
  value       = oci_core_instance.app.id
}

output "backups_bucket" {
  description = "Nightly pg_dump destination."
  value       = oci_objectstorage_bucket.backups.name
}

output "ssh_command" {
  description = "Convenience: the exact command to reach the box."
  value       = "ssh -i ~/.ssh/city_concierge_oracle ubuntu@${oci_core_instance.app.public_ip}"
}

output "next_steps" {
  description = "What Terraform deliberately does not do."
  value       = <<-EOT
    Terraform made the box. It does not make it useful:

      scp deploy/provision.sh ubuntu@${oci_core_instance.app.public_ip}:~
      ssh ubuntu@${oci_core_instance.app.public_ip} 'bash ~/provision.sh'
      # then: fill in ~/app/deploy/.env, restore the phase-01 dump, run deploy.sh
  EOT
}
