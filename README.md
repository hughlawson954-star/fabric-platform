# Fabric automation platform

Web-based design and deployment of a Cisco Nexus spine-leaf VXLAN EVPN fabric.
The web interface produces data (YAML); Ansible deploys it.

- web/        Fabric designer (Phase 1)
- fabrics/    One folder per fabric design
- templates/  Jinja2 templates
- roles/      Ansible roles (Phase 2)
- playbooks/  Deploy and validate playbooks (Phase 2)
- backend/    API service (Phase 3)
