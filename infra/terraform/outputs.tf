output "public_ip" {
  description = "Set this as the VM_HOST GitHub secret"
  value       = aws_eip.vm.public_ip
}

output "api_url" {
  value = "http://${aws_eip.vm.public_ip}"
}
